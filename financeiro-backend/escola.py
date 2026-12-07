"""Integracao Financeiro <-> Escola de Teologia do Aletheia.

Regra financeira (Aldair, 2026-12-07): atraso/inadimplencia NAO
bloqueia o aluno na Escola; bloqueia somente o certificado ate a
regularizacao. Stripe e o provedor da Escola em assinatura mensal
(Teologia 12 ciclos = R$ 499; idiomas R$ 49,99/mes), sem parcelamento
no cartao. Este modulo apenas espelha matriculas/cobrancas/pagamentos
(inclusive campos stripe_*); quem aplica a regra do certificado e o
Aletheia.

Entrada (Aletheia -> Financeiro):
    POST /escola/integracao/eventos   header X-Escola-Secret
    body {"event_id": ..., "type": ..., "payload": {...}}
    tipos: aluno.upsert, matricula.upsert, cobranca.upsert,
           pagamento.registrado, pagamento.estornado
    Idempotente por event_id (tabela escola_eventos_processados).

Saida (Financeiro -> Aletheia), ao registrar pagamento/estorno localmente:
    POST {ALETHEIA_API_URL}/api/secretaria/financeiro/webhook
    header X-Financeiro-Secret (mesmo ESCOLA_INTEGRATION_SECRET)
    body {"event_id": ..., "type": "pagamento.registrado"|"pagamento.estornado",
          "payload": {"cobranca_id", "valor_centavos", "pago_em", "forma",
                      "comprovante_ref"}}
    Falha do webhook nunca desfaz o pagamento local: o status/erro fica em
    escola_pagamentos para reenvio manual
    (POST /escola/pagamentos/{id}/webhook/reenviar).

Consulta/operacao (JWT, funcao administrador ou tesoureiro, ou superuser):
    GET  /escola/alunos
    GET  /escola/cobrancas            filtros: status, vencimento, aluno, curso
    GET  /escola/cobrancas/{external_id}
    POST /escola/cobrancas/{external_id}/pagamento
    POST /escola/cobrancas/{external_id}/estorno
    POST /escola/cobrancas/{external_id}/cancelar
    GET  /escola/relatorios/resumo    recebido/a receber/atrasado por curso
    GET  /escola/pagamentos/{id}/recibo   HTML simples

Valores sao sempre inteiros em centavos. Ver ESCOLA_INTEGRACAO.md.
"""
from __future__ import annotations

import datetime
import html
import json
import logging
import os
import re
import secrets
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

import crud
import models
import security
from database import get_db

router = APIRouter(prefix="/escola", tags=["Escola de Teologia"])
logger = logging.getLogger(__name__)

TIPOS_EVENTO = {
    "aluno.upsert",
    "matricula.upsert",
    "cobranca.upsert",
    "pagamento.registrado",
    "pagamento.estornado",
}
STATUS_COBRANCA = {"pendente", "paga", "atrasada", "cancelada", "estornada"}
_FUNCOES_PERMITIDAS = {"administrador", "tesoureiro"}
WEBHOOK_TIMEOUT_SEGUNDOS = 10
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --- Auth (duplicada de main.py para evitar import circular) ---
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


def get_current_user(db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)) -> models.Usuario:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Não foi possível validar as credenciais",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, security.SECRET_KEY, algorithms=[security.ALGORITHM])
        email = payload.get("sub")
        if email is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    user = crud.get_user_by_email(db, email=email)
    if user is None:
        raise credentials_exception
    return user


def require_escola_user(current_user: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    """So administrador, tesoureiro ou superuser operam a Escola. Resto: 403."""
    if not current_user.is_superuser and not current_user.is_active:
        raise HTTPException(status_code=403, detail="Conta suspensa. Por favor, entre em contato com o suporte.")
    if current_user.is_superuser or (current_user.funcao or "").strip().lower() in _FUNCOES_PERMITIDAS:
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Acesso negado. A Escola de Teologia exige função administrador ou tesoureiro.",
    )


# --- Schemas de entrada local ---
class PagamentoIn(BaseModel):
    valor_centavos: Optional[int] = Field(default=None, gt=0)
    pago_em: Optional[datetime.datetime] = None
    forma: Optional[str] = Field(default=None, max_length=50)
    comprovante_ref: Optional[str] = Field(default=None, max_length=500)

    @field_validator("forma", "comprovante_ref", mode="before")
    @classmethod
    def _limpar_texto(cls, valor):
        if isinstance(valor, str):
            valor = valor.strip()
            return valor or None
        return valor


class EstornoIn(BaseModel):
    pagamento_id: Optional[int] = None
    estornado_em: Optional[datetime.datetime] = None


# --- Helpers de validacao/normalizacao de payload de evento ---
def _erro(codigo: int, detalhe: str) -> HTTPException:
    return HTTPException(status_code=codigo, detail=detalhe)


def _get(dados: dict, *chaves: str):
    for chave in chaves:
        if isinstance(dados, dict) and dados.get(chave) not in (None, ""):
            return dados[chave]
    return None


def _external_id(valor, campo: str) -> str:
    if isinstance(valor, bool) or valor is None:
        raise _erro(422, f"Campo obrigatório ausente ou inválido: {campo}.")
    texto = str(valor).strip()
    if not texto or len(texto) > 200:
        raise _erro(422, f"Campo obrigatório ausente ou inválido: {campo}.")
    return texto


def _texto(valor, campo: str, *, obrigatorio: bool = False, maximo: int = 500) -> Optional[str]:
    if valor is None:
        if obrigatorio:
            raise _erro(422, f"Campo obrigatório ausente: {campo}.")
        return None
    texto = str(valor).strip()
    if not texto:
        if obrigatorio:
            raise _erro(422, f"Campo obrigatório ausente: {campo}.")
        return None
    if len(texto) > maximo:
        raise _erro(422, f"Campo {campo} excede {maximo} caracteres.")
    return texto


def _inteiro(valor, campo: str, *, minimo: Optional[int] = None) -> int:
    if isinstance(valor, bool):
        raise _erro(422, f"Campo {campo} deve ser um inteiro.")
    try:
        if isinstance(valor, float):
            if not valor.is_integer():
                raise ValueError
            numero = int(valor)
        elif isinstance(valor, str):
            numero = int(valor.strip())
        else:
            numero = int(valor)
    except (TypeError, ValueError):
        raise _erro(422, f"Campo {campo} deve ser um inteiro.")
    if minimo is not None and numero < minimo:
        raise _erro(422, f"Campo {campo} deve ser >= {minimo}.")
    return numero


def _valor_centavos(dados: dict, *, obrigatorio: bool = False) -> Optional[int]:
    """valor_centavos (inteiro) e a fonte; aceita `valor` em reais como fallback."""
    bruto = _get(dados, "valor_centavos")
    if bruto is not None:
        return _inteiro(bruto, "valor_centavos", minimo=1)
    bruto = _get(dados, "valor")
    if bruto is not None:
        try:
            centavos = int((Decimal(str(bruto)) * 100).to_integral_value())
        except (InvalidOperation, ValueError):
            raise _erro(422, "Campo valor deve ser numérico (em reais).")
        if centavos < 1:
            raise _erro(422, "Campo valor deve ser positivo.")
        return centavos
    if obrigatorio:
        raise _erro(422, "Campo obrigatório ausente: valor_centavos.")
    return None


def _data(valor, campo: str) -> Optional[datetime.date]:
    if valor is None:
        return None
    if isinstance(valor, datetime.datetime):
        return valor.date()
    if isinstance(valor, datetime.date):
        return valor
    texto = str(valor).strip()
    try:
        return datetime.date.fromisoformat(texto[:10])
    except ValueError:
        raise _erro(422, f"Campo {campo} deve ser uma data ISO (AAAA-MM-DD).")


def _datahora(valor, campo: str) -> Optional[datetime.datetime]:
    if valor is None:
        return None
    if isinstance(valor, datetime.datetime):
        resultado = valor
    elif isinstance(valor, datetime.date):
        resultado = datetime.datetime.combine(valor, datetime.time.min)
    else:
        texto = str(valor).strip().replace("Z", "+00:00")
        try:
            resultado = datetime.datetime.fromisoformat(texto)
        except ValueError:
            raise _erro(422, f"Campo {campo} deve ser uma data/hora ISO.")
    if resultado.tzinfo is not None:
        resultado = resultado.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return resultado


def _status_texto(valor, padrao: str) -> str:
    if valor is None:
        return padrao
    texto = re.sub(r"\s+", "_", str(valor).strip().lower())
    return texto[:50] or padrao


def _status_cobranca(valor) -> Optional[str]:
    if valor is None:
        return None
    texto = _status_texto(valor, "")
    sinonimos = {
        "pendente": "pendente", "aberta": "pendente", "aberto": "pendente",
        "aguardando": "pendente", "a_vencer": "pendente",
        "paga": "paga", "pago": "paga", "quitada": "paga", "quitado": "paga",
        "atrasada": "atrasada", "atrasado": "atrasada", "vencida": "atrasada",
        "vencido": "atrasada",
        "cancelada": "cancelada", "cancelado": "cancelada",
        "estornada": "estornada", "estornado": "estornada",
    }
    if texto not in sinonimos:
        raise _erro(422, f"Status de cobrança inválido: {valor!r}. Esperado um de {sorted(STATUS_COBRANCA)}.")
    return sinonimos[texto]


def _agora() -> datetime.datetime:
    return models._utcnow()


def _tocar(obj) -> None:
    obj.atualizado_em = _agora()


# --- Upserts a partir de eventos ---
def _upsert_aluno(db: Session, payload: dict) -> models.EscolaAluno:
    dados = payload.get("aluno") if isinstance(payload.get("aluno"), dict) else payload
    external_id = _external_id(
        _get(dados, "external_id", "aluno_external_id", "aluno_id", "id")
        or _get(payload, "aluno_external_id", "aluno_id"),
        "aluno external_id",
    )
    aluno = db.query(models.EscolaAluno).filter_by(external_id=external_id).first()
    nome = _texto(_get(dados, "nome", "aluno_nome", "name"), "nome", obrigatorio=aluno is None)
    contato = _texto(_get(dados, "contato", "telefone", "whatsapp", "celular"), "contato")
    email = _texto(_get(dados, "email"), "email")
    if email is not None and not _EMAIL_RE.match(email):
        raise _erro(422, "Campo email inválido.")
    if aluno is None:
        aluno = models.EscolaAluno(
            external_id=external_id, nome=nome, contato=contato, email=email,
            status=_status_texto(_get(dados, "status"), "ativo"),
        )
        db.add(aluno)
    else:
        if nome is not None:
            aluno.nome = nome
        if contato is not None:
            aluno.contato = contato
        if email is not None:
            aluno.email = email
        if _get(dados, "status") is not None:
            aluno.status = _status_texto(_get(dados, "status"), aluno.status)
        _tocar(aluno)
    db.flush()
    return aluno


def _upsert_matricula(db: Session, payload: dict) -> models.EscolaMatricula:
    dados = payload.get("matricula") if isinstance(payload.get("matricula"), dict) else payload
    external_id = _external_id(
        _get(dados, "external_id", "matricula_external_id", "matricula_id", "id")
        or _get(payload, "matricula_external_id", "matricula_id"),
        "matricula external_id",
    )
    aluno_external = _get(dados, "aluno_external_id", "aluno_id") or _get(payload, "aluno_external_id", "aluno_id")
    if aluno_external is None and isinstance(payload.get("aluno"), dict):
        aluno_external = _get(payload["aluno"], "external_id", "aluno_id", "id")
    matricula = db.query(models.EscolaMatricula).filter_by(external_id=external_id).first()
    aluno = None
    if aluno_external is not None:
        aluno = db.query(models.EscolaAluno).filter_by(external_id=str(aluno_external).strip()).first()
    elif matricula is not None:
        aluno = matricula.aluno  # upsert parcial: mantem o vinculo existente
    if aluno is None:
        # Cria o aluno junto se o payload trouxer os dados dele; senao o
        # evento fica sem processar (422) e pode ser reenviado apos o
        # aluno.upsert correspondente.
        fonte_aluno = payload.get("aluno") if isinstance(payload.get("aluno"), dict) else payload
        if aluno_external is not None and _get(fonte_aluno, "nome", "aluno_nome", "name"):
            aluno = _upsert_aluno(db, {**fonte_aluno, "external_id": aluno_external})
        else:
            raise _erro(422, "Aluno da matrícula não encontrado; envie aluno.upsert antes ou inclua nome/contato do aluno no payload.")

    stripe_campos = {
        campo: _texto(_get(dados, campo) or _get(payload, campo), campo)
        for campo in ("stripe_customer_id", "stripe_subscription_id",
                      "stripe_checkout_session_id",
                      "stripe_checkout_status", "stripe_status")
    }
    curso = _texto(_get(dados, "curso", "curso_nome") or _get(payload, "curso"), "curso")
    trilha = _texto(_get(dados, "trilha", "trilha_nome") or _get(payload, "trilha"), "trilha")
    inicio = _data(_get(dados, "inicio", "data_inicio") or _get(payload, "inicio", "data_inicio"), "inicio")
    fim = _data(_get(dados, "fim", "data_fim") or _get(payload, "fim", "data_fim"), "fim")
    if inicio and fim and fim < inicio:
        raise _erro(422, "Data de fim da matrícula anterior ao início.")
    if matricula is None:
        matricula = models.EscolaMatricula(
            external_id=external_id, aluno_id=aluno.id, curso=curso, trilha=trilha,
            status=_status_texto(_get(dados, "status"), "ativa"), inicio=inicio, fim=fim,
            **stripe_campos,
        )
        db.add(matricula)
    else:
        matricula.aluno_id = aluno.id
        if curso is not None:
            matricula.curso = curso
        if trilha is not None:
            matricula.trilha = trilha
        if inicio is not None:
            matricula.inicio = inicio
        if fim is not None:
            matricula.fim = fim
        if _get(dados, "status") is not None:
            matricula.status = _status_texto(_get(dados, "status"), matricula.status)
        for campo, valor in stripe_campos.items():
            if valor is not None:
                setattr(matricula, campo, valor)
        _tocar(matricula)
    db.flush()
    return matricula


def _upsert_cobranca(db: Session, payload: dict) -> models.EscolaCobranca:
    dados = payload.get("cobranca") if isinstance(payload.get("cobranca"), dict) else payload
    external_id = _external_id(
        _get(dados, "external_id", "cobranca_external_id", "cobranca_id", "id")
        or _get(payload, "cobranca_external_id", "cobranca_id"),
        "cobranca external_id",
    )
    matricula_external = (
        _get(dados, "matricula_external_id", "matricula_id")
        or _get(payload, "matricula_external_id", "matricula_id")
    )
    if matricula_external is None and isinstance(payload.get("matricula"), dict):
        matricula_external = _get(payload["matricula"], "external_id", "matricula_id", "id")
    cobranca = db.query(models.EscolaCobranca).filter_by(external_id=external_id).first()
    matricula = None
    if matricula_external is not None:
        matricula = db.query(models.EscolaMatricula).filter_by(external_id=str(matricula_external).strip()).first()
    elif cobranca is not None:
        matricula = cobranca.matricula  # upsert parcial: mantem o vinculo existente
    if matricula is None:
        if matricula_external is None:
            raise _erro(422, "Campo obrigatório ausente: matricula_id.")
        # Cria matricula/aluno junto se o payload for autossuficiente.
        fonte = payload.get("matricula") if isinstance(payload.get("matricula"), dict) else {}
        matricula = _upsert_matricula(db, {
            **fonte,
            "external_id": matricula_external,
            "aluno_external_id": _get(payload, "aluno_external_id", "aluno_id"),
            "aluno": payload.get("aluno"),
            "nome": _get(payload, "nome", "aluno_nome"),
            "contato": _get(payload, "contato", "telefone", "whatsapp"),
            "email": _get(payload, "email"),
            "curso": _get(payload, "curso") or _get(dados, "curso"),
            "trilha": _get(payload, "trilha") or _get(dados, "trilha"),
        })

    valor = _valor_centavos(dados)
    if valor is None:
        valor = _valor_centavos(payload)
    if valor is None and cobranca is None:
        raise _erro(422, "Campo obrigatório ausente: valor_centavos.")
    vencimento = _data(_get(dados, "vencimento", "data_vencimento") or _get(payload, "vencimento"), "vencimento")
    status_novo = _status_cobranca(_get(dados, "status") or _get(payload, "status"))
    if status_novo == "atrasada":
        status_novo = "pendente"  # atrasada e derivada do vencimento na leitura
    parcela_numero = _get(dados, "parcela_numero", "parcela")
    parcela_total = _get(dados, "parcela_total", "total_parcelas", "parcelas_total")
    parcela_numero = _inteiro(parcela_numero, "parcela_numero", minimo=1) if parcela_numero is not None else None
    parcela_total = _inteiro(parcela_total, "parcela_total", minimo=1) if parcela_total is not None else None
    if parcela_numero and parcela_total and parcela_numero > parcela_total:
        raise _erro(422, "parcela_numero maior que parcela_total.")
    descricao = _texto(_get(dados, "descricao", "description"), "descricao")

    if cobranca is None:
        if descricao is None:
            base = matricula.curso or matricula.trilha or "Escola de Teologia"
            descricao = f"{base} - parcela {parcela_numero}/{parcela_total}" if parcela_numero else base
        cobranca = models.EscolaCobranca(
            external_id=external_id, matricula_id=matricula.id, descricao=descricao,
            valor_centavos=valor, vencimento=vencimento, status=status_novo or "pendente",
            parcela_numero=parcela_numero, parcela_total=parcela_total,
        )
        db.add(cobranca)
    else:
        cobranca.matricula_id = matricula.id
        if descricao is not None:
            cobranca.descricao = descricao
        if valor is not None:
            cobranca.valor_centavos = valor
        if vencimento is not None:
            cobranca.vencimento = vencimento
        if status_novo is not None:
            cobranca.status = status_novo
        if parcela_numero is not None:
            cobranca.parcela_numero = parcela_numero
        if parcela_total is not None:
            cobranca.parcela_total = parcela_total
        _tocar(cobranca)
    db.flush()
    return cobranca


def _total_registrado(cobranca: models.EscolaCobranca) -> int:
    return sum(p.valor_centavos for p in cobranca.pagamentos if p.status == "registrado")


def _recalcular_status(cobranca: models.EscolaCobranca) -> None:
    """paga se os pagamentos registrados cobrem o valor; senao pendente
    (atrasada e derivada). Cancelada nao e mexida aqui."""
    if cobranca.status == "cancelada":
        return
    total = _total_registrado(cobranca)
    cobranca.status = "paga" if total >= cobranca.valor_centavos and total > 0 else "pendente"
    _tocar(cobranca)


def _buscar_cobranca(db: Session, external_id: str) -> Optional[models.EscolaCobranca]:
    return (
        db.query(models.EscolaCobranca)
        .options(
            joinedload(models.EscolaCobranca.matricula).joinedload(models.EscolaMatricula.aluno),
            selectinload(models.EscolaCobranca.pagamentos),
        )
        .filter(models.EscolaCobranca.external_id == external_id)
        .first()
    )


def _cobranca_do_payload(db: Session, payload: dict) -> models.EscolaCobranca:
    dados = payload.get("cobranca") if isinstance(payload.get("cobranca"), dict) else payload
    external_id = _external_id(
        _get(dados, "cobranca_external_id", "cobranca_id", "external_id", "id")
        or _get(payload, "cobranca_external_id", "cobranca_id"),
        "cobranca_id",
    )
    cobranca = _buscar_cobranca(db, external_id)
    if cobranca is not None:
        return cobranca
    # Sem cobranca previa: so cria se o payload trouxer matricula+valor.
    if _get(payload, "matricula_external_id", "matricula_id") and _valor_centavos(payload) is not None:
        return _upsert_cobranca(db, {**payload, "external_id": external_id})
    raise _erro(422, "Cobrança não encontrada; envie cobranca.upsert antes do pagamento/estorno.")


def _evento_pagamento(db: Session, event_id: str, payload: dict) -> dict:
    cobranca = _cobranca_do_payload(db, payload)
    if cobranca.status == "cancelada":
        raise _erro(409, "Cobrança cancelada não aceita pagamento; reabra com cobranca.upsert antes.")
    valor = _valor_centavos(payload) or max(cobranca.valor_centavos - _total_registrado(cobranca), 0) or cobranca.valor_centavos
    pagamento = models.EscolaPagamento(
        cobranca_id=cobranca.id,
        valor_centavos=valor,
        pago_em=_datahora(_get(payload, "pago_em", "data_pagamento", "pagoEm"), "pago_em") or _agora(),
        forma=_texto(_get(payload, "forma", "metodo_pagamento", "metodo"), "forma", maximo=50) or "manual",
        comprovante_ref=_texto(_get(payload, "comprovante_ref", "comprovante"), "comprovante_ref"),
        stripe_invoice_id=_texto(_get(payload, "stripe_invoice_id"), "stripe_invoice_id"),
        stripe_payment_intent_id=_texto(_get(payload, "stripe_payment_intent_id"), "stripe_payment_intent_id"),
        stripe_charge_id=_texto(_get(payload, "stripe_charge_id"), "stripe_charge_id"),
        status="registrado",
        external_event_id=event_id,
    )
    db.add(pagamento)
    db.flush()
    db.refresh(cobranca)
    _recalcular_status(cobranca)
    return {"cobranca_external_id": cobranca.external_id, "pagamento_id": pagamento.id, "cobranca_status": cobranca.status}


def _evento_estorno(db: Session, event_id: str, payload: dict) -> dict:
    cobranca = _cobranca_do_payload(db, payload)
    pagamento = None
    ref = _get(payload, "pagamento_id", "pagamento_external_id")
    if ref is not None:
        pagamento = (
            db.query(models.EscolaPagamento)
            .filter(models.EscolaPagamento.cobranca_id == cobranca.id)
            .filter(or_(
                models.EscolaPagamento.external_event_id == str(ref),
                models.EscolaPagamento.id == (ref if isinstance(ref, int) and not isinstance(ref, bool) else -1),
            ))
            .first()
        )
    if pagamento is None:
        registrados = [p for p in cobranca.pagamentos if p.status == "registrado"]
        pagamento = max(registrados, key=lambda p: (p.pago_em, p.id)) if registrados else None
    estornado_em = _datahora(_get(payload, "estornado_em", "pago_em"), "estornado_em") or _agora()
    if pagamento is None:
        pagamento = models.EscolaPagamento(
            cobranca_id=cobranca.id,
            valor_centavos=_valor_centavos(payload) or cobranca.valor_centavos,
            pago_em=_datahora(_get(payload, "pago_em"), "pago_em") or estornado_em,
            forma=_texto(_get(payload, "forma", "metodo_pagamento"), "forma", maximo=50) or "manual",
            comprovante_ref=_texto(_get(payload, "comprovante_ref"), "comprovante_ref"),
            stripe_invoice_id=_texto(_get(payload, "stripe_invoice_id"), "stripe_invoice_id"),
            stripe_payment_intent_id=_texto(_get(payload, "stripe_payment_intent_id"), "stripe_payment_intent_id"),
            stripe_charge_id=_texto(_get(payload, "stripe_charge_id"), "stripe_charge_id"),
            status="estornado",
            external_event_id=event_id,
            estornado_em=estornado_em,
        )
        db.add(pagamento)
    else:
        pagamento.status = "estornado"
        pagamento.estornado_em = estornado_em
        _tocar(pagamento)
    db.flush()
    db.refresh(cobranca)
    if _total_registrado(cobranca) == 0:
        cobranca.status = "estornada"
        _tocar(cobranca)
    else:
        _recalcular_status(cobranca)
    return {"cobranca_external_id": cobranca.external_id, "pagamento_id": pagamento.id, "cobranca_status": cobranca.status}


def _processar_evento(db: Session, event_id: str, tipo: str, payload: dict) -> dict:
    if tipo == "aluno.upsert":
        aluno = _upsert_aluno(db, payload)
        return {"aluno_external_id": aluno.external_id}
    if tipo == "matricula.upsert":
        matricula = _upsert_matricula(db, payload)
        return {"matricula_external_id": matricula.external_id, "aluno_external_id": matricula.aluno.external_id}
    if tipo == "cobranca.upsert":
        cobranca = _upsert_cobranca(db, payload)
        return {"cobranca_external_id": cobranca.external_id, "cobranca_status": _status_efetivo(cobranca)}
    if tipo == "pagamento.registrado":
        return _evento_pagamento(db, event_id, payload)
    if tipo == "pagamento.estornado":
        return _evento_estorno(db, event_id, payload)
    raise _erro(422, f"Tipo de evento desconhecido: {tipo!r}. Esperado um de {sorted(TIPOS_EVENTO)}.")


# --- Serializacao ---
def _iso(valor) -> Optional[str]:
    return valor.isoformat() if valor is not None else None


def _status_efetivo(cobranca: models.EscolaCobranca) -> str:
    if cobranca.status in ("pendente", "atrasada"):
        if cobranca.vencimento and cobranca.vencimento < datetime.date.today():
            return "atrasada"
        return "pendente"
    return cobranca.status


def _aluno_dict(aluno: models.EscolaAluno) -> dict:
    return {
        "id": aluno.id, "external_id": aluno.external_id, "nome": aluno.nome,
        "contato": aluno.contato, "email": aluno.email, "status": aluno.status,
        "criado_em": _iso(aluno.criado_em), "atualizado_em": _iso(aluno.atualizado_em),
    }


def _matricula_dict(matricula: models.EscolaMatricula) -> dict:
    # Espelho da regra do Aletheia: pendencia financeira bloqueia so o
    # certificado; o aluno continua estudando.
    hoje = datetime.date.today()
    atrasadas = [c for c in (matricula.cobrancas or [])
                 if c.status in ("pendente", "atrasada")
                 and c.vencimento and c.vencimento < hoje]
    saldo_atrasado = sum(
        max(c.valor_centavos - _total_registrado(c), 0) for c in atrasadas)
    return {
        "id": matricula.id, "external_id": matricula.external_id,
        "aluno_external_id": matricula.aluno.external_id if matricula.aluno else None,
        "curso": matricula.curso, "trilha": matricula.trilha, "status": matricula.status,
        "inicio": _iso(matricula.inicio), "fim": _iso(matricula.fim),
        "stripe_customer_id": matricula.stripe_customer_id,
        "stripe_subscription_id": matricula.stripe_subscription_id,
        "stripe_checkout_session_id": matricula.stripe_checkout_session_id,
        "stripe_checkout_status": matricula.stripe_checkout_status,
        "stripe_status": matricula.stripe_status,
        "certificado_bloqueado_financeiro": (
            matricula.status == "inadimplente" or saldo_atrasado > 0),
        "cobrancas_atrasadas": len(atrasadas),
        "saldo_atrasado_centavos": saldo_atrasado,
        "criado_em": _iso(matricula.criado_em), "atualizado_em": _iso(matricula.atualizado_em),
    }


def _pagamento_dict(pagamento: models.EscolaPagamento) -> dict:
    return {
        "id": pagamento.id, "cobranca_id": pagamento.cobranca_id,
        "valor_centavos": pagamento.valor_centavos, "pago_em": _iso(pagamento.pago_em),
        "forma": pagamento.forma, "comprovante_ref": pagamento.comprovante_ref,
        "stripe_invoice_id": pagamento.stripe_invoice_id,
        "stripe_payment_intent_id": pagamento.stripe_payment_intent_id,
        "stripe_charge_id": pagamento.stripe_charge_id,
        "status": pagamento.status, "external_event_id": pagamento.external_event_id,
        "registrado_por_id": pagamento.registrado_por_id,
        "estornado_em": _iso(pagamento.estornado_em), "estornado_por_id": pagamento.estornado_por_id,
        "webhook_status": pagamento.webhook_status, "webhook_event_id": pagamento.webhook_event_id,
        "webhook_erro": pagamento.webhook_erro, "webhook_tentativas": pagamento.webhook_tentativas,
        "webhook_enviado_em": _iso(pagamento.webhook_enviado_em),
        "criado_em": _iso(pagamento.criado_em), "atualizado_em": _iso(pagamento.atualizado_em),
    }


def _cobranca_dict(cobranca: models.EscolaCobranca, *, incluir_pagamentos: bool = False) -> dict:
    pago = _total_registrado(cobranca)
    dados = {
        "id": cobranca.id, "external_id": cobranca.external_id,
        "descricao": cobranca.descricao, "valor_centavos": cobranca.valor_centavos,
        "valor_pago_centavos": pago,
        "saldo_centavos": max(cobranca.valor_centavos - pago, 0),
        "vencimento": _iso(cobranca.vencimento), "status": _status_efetivo(cobranca),
        "parcela_numero": cobranca.parcela_numero, "parcela_total": cobranca.parcela_total,
        "matricula": _matricula_dict(cobranca.matricula) if cobranca.matricula else None,
        "aluno": _aluno_dict(cobranca.matricula.aluno) if cobranca.matricula and cobranca.matricula.aluno else None,
        "atualizado_por_id": cobranca.atualizado_por_id,
        "criado_em": _iso(cobranca.criado_em), "atualizado_em": _iso(cobranca.atualizado_em),
    }
    if incluir_pagamentos:
        dados["pagamentos"] = [_pagamento_dict(p) for p in sorted(cobranca.pagamentos, key=lambda p: (p.pago_em, p.id))]
    return dados


# --- Webhook de volta para o Aletheia ---
def _webhook_config() -> Optional[tuple[str, str]]:
    base = (os.environ.get("ALETHEIA_API_URL") or "").strip().rstrip("/")
    segredo = os.environ.get("ESCOLA_INTEGRATION_SECRET") or ""
    if not base or not segredo:
        return None
    return base, segredo


def _post_webhook(url: str, headers: dict, body: dict):
    return httpx.post(url, headers=headers, json=body, timeout=WEBHOOK_TIMEOUT_SEGUNDOS)


def _preparar_webhook(pagamento: models.EscolaPagamento, *, novo_evento: bool = False) -> None:
    if novo_evento or not pagamento.webhook_event_id:
        pagamento.webhook_event_id = str(uuid.uuid4())
    pagamento.webhook_status = "pendente" if _webhook_config() else "nao_configurado"
    pagamento.webhook_erro = None


def _enviar_webhook(db: Session, pagamento: models.EscolaPagamento, tipo: str) -> dict:
    """Envia (ou registra a falha) sem nunca desfazer o pagamento local."""
    config = _webhook_config()
    if config is None:
        pagamento.webhook_status = "nao_configurado"
        _tocar(pagamento)
        db.commit()
        return {"status": "nao_configurado", "event_id": pagamento.webhook_event_id, "erro": None}
    base, segredo = config
    if not pagamento.webhook_event_id:
        pagamento.webhook_event_id = str(uuid.uuid4())
    cobranca = pagamento.cobranca
    momento = pagamento.estornado_em if tipo == "pagamento.estornado" and pagamento.estornado_em else pagamento.pago_em
    body = {
        "event_id": pagamento.webhook_event_id,
        "type": tipo,
        "payload": {
            "cobranca_id": cobranca.external_id,
            "valor_centavos": pagamento.valor_centavos,
            "pago_em": momento.isoformat() + "Z" if momento and momento.tzinfo is None else _iso(momento),
            "forma": pagamento.forma,
            "comprovante_ref": pagamento.comprovante_ref,
        },
    }
    pagamento.webhook_status = "pendente"
    pagamento.webhook_tentativas = (pagamento.webhook_tentativas or 0) + 1
    _tocar(pagamento)
    db.commit()
    try:
        resp = _post_webhook(
            f"{base}/api/secretaria/financeiro/webhook",
            {"X-Financeiro-Secret": segredo, "Content-Type": "application/json"},
            body,
        )
        if resp.status_code >= 400:
            raise ValueError(f"Aletheia recusou o webhook (HTTP {resp.status_code}): {resp.text[:300]}")
    except Exception as exc:  # rede, HTTP ou erro inesperado: registra e segue
        pagamento.webhook_status = "erro"
        pagamento.webhook_erro = str(exc)[:1000]
        _tocar(pagamento)
        db.commit()
        logger.warning("Webhook Escola falhou (pagamento %s): %s", pagamento.id, exc)
        return {"status": "erro", "event_id": pagamento.webhook_event_id, "erro": pagamento.webhook_erro}
    pagamento.webhook_status = "enviado"
    pagamento.webhook_erro = None
    pagamento.webhook_enviado_em = _agora()
    _tocar(pagamento)
    db.commit()
    return {"status": "enviado", "event_id": pagamento.webhook_event_id, "erro": None}


# --- Endpoint de integracao (Aletheia -> Financeiro) ---
@router.post("/integracao/eventos")
async def receber_evento(
    request: Request,
    db: Session = Depends(get_db),
    x_escola_secret: Optional[str] = Header(default=None, alias="X-Escola-Secret"),
):
    segredo = os.environ.get("ESCOLA_INTEGRATION_SECRET") or ""
    if not segredo:
        raise _erro(503, "Integração da Escola não configurada (ESCOLA_INTEGRATION_SECRET ausente).")
    if not x_escola_secret or not secrets.compare_digest(
        x_escola_secret.encode("utf-8"), segredo.encode("utf-8")
    ):
        raise _erro(401, "Segredo de integração inválido.")
    try:
        corpo = await request.json()
    except Exception:
        raise _erro(422, "Body deve ser JSON {event_id, type, payload}.")
    if not isinstance(corpo, dict):
        raise _erro(422, "Body deve ser JSON {event_id, type, payload}.")
    event_id = _external_id(corpo.get("event_id"), "event_id")
    tipo = corpo.get("type")
    if tipo not in TIPOS_EVENTO:
        raise _erro(422, f"Tipo de evento desconhecido: {tipo!r}. Esperado um de {sorted(TIPOS_EVENTO)}.")
    payload = corpo.get("payload")
    if not isinstance(payload, dict):
        raise _erro(422, "Campo payload deve ser um objeto JSON.")
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)

    existente = db.query(models.EscolaEventoProcessado).filter_by(event_id=event_id).first()
    if existente is not None:
        if existente.type != tipo or existente.payload != payload_json:
            raise _erro(409, "event_id já processado com outro type/payload.")
        return {"ok": True, "event_id": event_id, "type": tipo, "status": "duplicado", "duplicado": True}

    try:
        resultado = _processar_evento(db, event_id, tipo, payload)
        db.add(models.EscolaEventoProcessado(event_id=event_id, type=tipo, payload=payload_json))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        # Corrida entre dois envios do mesmo evento: o outro venceu.
        if db.query(models.EscolaEventoProcessado).filter_by(event_id=event_id).first() is not None:
            return {"ok": True, "event_id": event_id, "type": tipo, "status": "duplicado", "duplicado": True}
        raise _erro(409, "Conflito ao processar o evento; tente novamente.")
    return {"ok": True, "event_id": event_id, "type": tipo, "status": "processado", "duplicado": False, "resultado": resultado}


# --- Consulta e operacao (administrador/tesoureiro/superuser) ---
@router.get("/alunos")
def listar_alunos(
    status_aluno: Optional[str] = Query(default=None, alias="status"),
    busca: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    query = db.query(models.EscolaAluno)
    if status_aluno:
        query = query.filter(models.EscolaAluno.status == _status_texto(status_aluno, ""))
    if busca:
        termo = f"%{busca.strip()}%"
        query = query.filter(or_(
            models.EscolaAluno.nome.ilike(termo),
            models.EscolaAluno.email.ilike(termo),
            models.EscolaAluno.contato.ilike(termo),
            models.EscolaAluno.external_id == busca.strip(),
        ))
    alunos = query.order_by(models.EscolaAluno.nome, models.EscolaAluno.id).offset(offset).limit(limit).all()
    return [_aluno_dict(a) for a in alunos]


@router.get("/cobrancas")
def listar_cobrancas(
    status_cobranca: Optional[str] = Query(default=None, alias="status"),
    vencimento: Optional[datetime.date] = Query(default=None),
    vencimento_de: Optional[datetime.date] = Query(default=None),
    vencimento_ate: Optional[datetime.date] = Query(default=None),
    aluno: Optional[str] = Query(default=None),
    aluno_external_id: Optional[str] = Query(default=None),
    curso: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    query = (
        db.query(models.EscolaCobranca)
        .join(models.EscolaMatricula, models.EscolaCobranca.matricula_id == models.EscolaMatricula.id)
        .join(models.EscolaAluno, models.EscolaMatricula.aluno_id == models.EscolaAluno.id)
        .options(
            joinedload(models.EscolaCobranca.matricula).joinedload(models.EscolaMatricula.aluno),
            selectinload(models.EscolaCobranca.pagamentos),
        )
    )
    if status_cobranca:
        status_norm = _status_cobranca(status_cobranca)
        hoje = datetime.date.today()
        if status_norm == "atrasada":
            query = query.filter(or_(
                models.EscolaCobranca.status == "atrasada",
                and_(models.EscolaCobranca.status == "pendente",
                     models.EscolaCobranca.vencimento.isnot(None),
                     models.EscolaCobranca.vencimento < hoje),
            ))
        elif status_norm == "pendente":
            query = query.filter(
                models.EscolaCobranca.status.in_(["pendente", "atrasada"]),
                or_(models.EscolaCobranca.vencimento.is_(None),
                    models.EscolaCobranca.vencimento >= hoje),
            )
        else:
            query = query.filter(models.EscolaCobranca.status == status_norm)
    if vencimento:
        query = query.filter(models.EscolaCobranca.vencimento == vencimento)
    if vencimento_de:
        query = query.filter(models.EscolaCobranca.vencimento >= vencimento_de)
    if vencimento_ate:
        query = query.filter(models.EscolaCobranca.vencimento <= vencimento_ate)
    if aluno_external_id:
        query = query.filter(models.EscolaAluno.external_id == aluno_external_id.strip())
    if aluno:
        termo = f"%{aluno.strip()}%"
        query = query.filter(or_(
            models.EscolaAluno.external_id == aluno.strip(),
            models.EscolaAluno.nome.ilike(termo),
            models.EscolaAluno.email.ilike(termo),
        ))
    if curso:
        termo = f"%{curso.strip()}%"
        query = query.filter(or_(models.EscolaMatricula.curso.ilike(termo),
                                  models.EscolaMatricula.trilha.ilike(termo)))
    cobrancas = (
        query.order_by(models.EscolaCobranca.vencimento.is_(None),
                       models.EscolaCobranca.vencimento, models.EscolaCobranca.id)
        .offset(offset).limit(limit).all()
    )
    return [_cobranca_dict(c) for c in cobrancas]


@router.get("/cobrancas/{external_id}")
def detalhar_cobranca(
    external_id: str,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    cobranca = _buscar_cobranca(db, external_id)
    if cobranca is None:
        raise _erro(404, "Cobrança não encontrada.")
    return _cobranca_dict(cobranca, incluir_pagamentos=True)


@router.post("/cobrancas/{external_id}/pagamento")
def registrar_pagamento(
    external_id: str,
    dados: Optional[PagamentoIn] = None,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    dados = dados or PagamentoIn()
    cobranca = _buscar_cobranca(db, external_id)
    if cobranca is None:
        raise _erro(404, "Cobrança não encontrada.")
    if cobranca.status == "cancelada":
        raise _erro(409, "Cobrança cancelada não aceita pagamento.")
    if cobranca.status == "estornada":
        raise _erro(409, "Cobrança estornada não aceita pagamento; reabra pelo Aletheia (cobranca.upsert).")
    saldo = cobranca.valor_centavos - _total_registrado(cobranca)
    if saldo <= 0:
        raise _erro(409, "Cobrança já está paga.")
    valor = dados.valor_centavos if dados.valor_centavos is not None else saldo
    if valor > saldo:
        raise _erro(422, f"Valor do pagamento excede o saldo da cobrança ({saldo} centavos).")
    pagamento = models.EscolaPagamento(
        cobranca_id=cobranca.id,
        valor_centavos=valor,
        pago_em=_datahora(dados.pago_em, "pago_em") or _agora(),
        forma=dados.forma or "manual",
        comprovante_ref=dados.comprovante_ref,
        status="registrado",
        registrado_por_id=current_user.id,
    )
    _preparar_webhook(pagamento)
    db.add(pagamento)
    db.flush()
    db.refresh(cobranca)
    cobranca.atualizado_por_id = current_user.id
    _recalcular_status(cobranca)
    db.commit()
    db.refresh(pagamento)
    db.refresh(cobranca)
    webhook = _enviar_webhook(db, pagamento, "pagamento.registrado")
    db.refresh(pagamento)
    db.refresh(cobranca)
    return {"ok": True, "pagamento": _pagamento_dict(pagamento),
            "cobranca": _cobranca_dict(cobranca, incluir_pagamentos=True), "webhook": webhook}


@router.post("/cobrancas/{external_id}/estorno")
def registrar_estorno(
    external_id: str,
    dados: Optional[EstornoIn] = None,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    dados = dados or EstornoIn()
    cobranca = _buscar_cobranca(db, external_id)
    if cobranca is None:
        raise _erro(404, "Cobrança não encontrada.")
    if cobranca.status == "cancelada":
        raise _erro(409, "Cobrança cancelada não aceita estorno.")
    registrados = [p for p in cobranca.pagamentos if p.status == "registrado"]
    if dados.pagamento_id is not None:
        pagamento = next((p for p in registrados if p.id == dados.pagamento_id), None)
        if pagamento is None:
            raise _erro(404, "Pagamento registrado não encontrado nesta cobrança.")
    elif registrados:
        pagamento = max(registrados, key=lambda p: (p.pago_em, p.id))
    else:
        raise _erro(409, "Cobrança sem pagamento registrado para estornar.")
    pagamento.status = "estornado"
    pagamento.estornado_em = _datahora(dados.estornado_em, "estornado_em") or _agora()
    pagamento.estornado_por_id = current_user.id
    _preparar_webhook(pagamento, novo_evento=True)
    _tocar(pagamento)
    db.flush()
    db.refresh(cobranca)
    cobranca.atualizado_por_id = current_user.id
    if _total_registrado(cobranca) == 0:
        cobranca.status = "estornada"
        _tocar(cobranca)
    else:
        _recalcular_status(cobranca)
    db.commit()
    db.refresh(pagamento)
    db.refresh(cobranca)
    webhook = _enviar_webhook(db, pagamento, "pagamento.estornado")
    db.refresh(pagamento)
    db.refresh(cobranca)
    return {"ok": True, "pagamento": _pagamento_dict(pagamento),
            "cobranca": _cobranca_dict(cobranca, incluir_pagamentos=True), "webhook": webhook}


@router.post("/cobrancas/{external_id}/cancelar")
def cancelar_cobranca(
    external_id: str,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    cobranca = _buscar_cobranca(db, external_id)
    if cobranca is None:
        raise _erro(404, "Cobrança não encontrada.")
    if cobranca.status == "cancelada":
        return {"ok": True, "cobranca": _cobranca_dict(cobranca, incluir_pagamentos=True)}
    if cobranca.status == "paga":
        raise _erro(409, "Cobrança paga não pode ser cancelada; estorne o pagamento antes.")
    if _total_registrado(cobranca) > 0:
        raise _erro(409, "Cobrança com pagamento registrado: estorne antes de cancelar.")
    cobranca.status = "cancelada"
    cobranca.atualizado_por_id = current_user.id
    _tocar(cobranca)
    db.commit()
    db.refresh(cobranca)
    return {"ok": True, "cobranca": _cobranca_dict(cobranca, incluir_pagamentos=True)}


@router.post("/pagamentos/{pagamento_id}/webhook/reenviar")
def reenviar_webhook(
    pagamento_id: int,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    pagamento = (
        db.query(models.EscolaPagamento)
        .options(joinedload(models.EscolaPagamento.cobranca))
        .filter(models.EscolaPagamento.id == pagamento_id)
        .first()
    )
    if pagamento is None:
        raise _erro(404, "Pagamento não encontrado.")
    if pagamento.external_event_id and not pagamento.webhook_event_id:
        raise _erro(409, "Pagamento veio do Aletheia por evento; não há webhook para reenviar.")
    if _webhook_config() is None:
        raise _erro(409, "Webhook não configurado (defina ALETHEIA_API_URL e ESCOLA_INTEGRATION_SECRET).")
    tipo = "pagamento.estornado" if pagamento.status == "estornado" else "pagamento.registrado"
    webhook = _enviar_webhook(db, pagamento, tipo)
    db.refresh(pagamento)
    return {"ok": True, "pagamento": _pagamento_dict(pagamento), "webhook": webhook}


@router.get("/relatorios/resumo")
def relatorio_resumo(
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    """Totais em centavos por curso.

    recebido: pagamentos registrados (cobrança marcada paga pelo Aletheia sem
    pagamento local conta pelo valor da cobrança). a_receber: saldo pendente
    ainda não vencido. atrasado: saldo vencido. total_a_receber = soma dos dois.
    Canceladas/estornadas ficam fora do a receber/atrasado.
    """
    cobrancas = (
        db.query(models.EscolaCobranca)
        .options(joinedload(models.EscolaCobranca.matricula),
                 selectinload(models.EscolaCobranca.pagamentos))
        .all()
    )
    hoje = datetime.date.today()
    por_curso: dict[str, dict] = {}
    for cobranca in cobrancas:
        matricula = cobranca.matricula
        curso = (matricula.curso or matricula.trilha or "Sem curso") if matricula else "Sem curso"
        item = por_curso.setdefault(curso, {
            "curso": curso, "recebido_centavos": 0, "a_receber_centavos": 0,
            "atrasado_centavos": 0, "total_a_receber_centavos": 0,
            "quantidade_cobrancas": 0, "quantidade_pagas": 0,
            "quantidade_pendentes": 0, "quantidade_atrasadas": 0,
        })
        pago = _total_registrado(cobranca)
        recebido = max(pago, cobranca.valor_centavos) if cobranca.status == "paga" else pago
        item["recebido_centavos"] += recebido
        item["quantidade_cobrancas"] += 1
        efetivo = _status_efetivo(cobranca)
        if efetivo == "paga":
            item["quantidade_pagas"] += 1
        elif efetivo in ("pendente", "atrasada"):
            saldo = max(cobranca.valor_centavos - pago, 0)
            if cobranca.vencimento and cobranca.vencimento < hoje:
                item["atrasado_centavos"] += saldo
                item["quantidade_atrasadas"] += 1
            else:
                item["a_receber_centavos"] += saldo
                item["quantidade_pendentes"] += 1
    for item in por_curso.values():
        item["total_a_receber_centavos"] = item["a_receber_centavos"] + item["atrasado_centavos"]
    lista = sorted(por_curso.values(), key=lambda i: i["curso"].lower())
    totais = {
        chave: sum(item[chave] for item in lista)
        for chave in ("recebido_centavos", "a_receber_centavos", "atrasado_centavos",
                      "total_a_receber_centavos", "quantidade_cobrancas",
                      "quantidade_pagas", "quantidade_pendentes", "quantidade_atrasadas")
    }
    return {"totais": totais, "por_curso": lista, "gerado_em": _agora().isoformat() + "Z"}


def _formatar_brl(centavos: int) -> str:
    valor = f"{centavos / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {valor}"


@router.get("/pagamentos/{pagamento_id}/recibo", response_class=HTMLResponse)
def recibo_pagamento(
    pagamento_id: int,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(require_escola_user),
):
    pagamento = (
        db.query(models.EscolaPagamento)
        .options(
            joinedload(models.EscolaPagamento.cobranca)
            .joinedload(models.EscolaCobranca.matricula)
            .joinedload(models.EscolaMatricula.aluno)
        )
        .filter(models.EscolaPagamento.id == pagamento_id)
        .first()
    )
    if pagamento is None:
        raise _erro(404, "Pagamento não encontrado.")
    cobranca = pagamento.cobranca
    matricula = cobranca.matricula if cobranca else None
    aluno = matricula.aluno if matricula else None
    esc = lambda v: html.escape(str(v)) if v is not None else "—"  # noqa: E731
    titulo = "Recibo de pagamento — Escola de Teologia"
    if pagamento.status == "estornado":
        titulo += " (ESTORNADO)"
    corpo = f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8"><title>{esc(titulo)}</title></head>
<body style="font-family: sans-serif; max-width: 640px; margin: 2rem auto; line-height: 1.5">
<h1 style="font-size: 1.25rem">{esc(titulo)}</h1>
<p>Recebemos de <strong>{esc(aluno.nome if aluno else None)}</strong> o valor de
<strong>{esc(_formatar_brl(pagamento.valor_centavos))}</strong>
referente a {esc(cobranca.descricao if cobranca else None)}
({esc((matricula.curso or matricula.trilha) if matricula else None)}).</p>
<ul>
<li>Data do pagamento: {esc(pagamento.pago_em.strftime('%d/%m/%Y %H:%M') if pagamento.pago_em else None)}</li>
<li>Forma: {esc(pagamento.forma)}</li>
<li>Comprovante: {esc(pagamento.comprovante_ref)}</li>
<li>Cobrança: {esc(cobranca.external_id if cobranca else None)}</li>
<li>Status: {esc(pagamento.status)}</li>
</ul>
</body></html>"""
    return HTMLResponse(content=corpo)
