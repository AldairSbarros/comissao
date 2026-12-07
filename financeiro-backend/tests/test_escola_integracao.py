"""Testes da integracao Financeiro <-> Escola de Teologia (escola.py).

Cobre: segredo obrigatorio, idempotencia por event_id, upserts de
aluno/matricula/cobranca, pagamento/estorno por evento e locais,
cancelamento, autorizacao (tesoureiro/administrador x dirigente),
filtros, relatorio por curso, recibo e webhook de volta (sucesso,
falha sem desfazer o pagamento e reenvio manual).
Dados 100% ficticios.
"""
import datetime

import pytest

import crud
import escola
import models
import schemas
import security

SEGREDO = "segredo-de-teste-escola"


@pytest.fixture()
def escola_env(monkeypatch):
    monkeypatch.setenv("ESCOLA_INTEGRATION_SECRET", SEGREDO)
    monkeypatch.delenv("ALETHEIA_API_URL", raising=False)
    return SEGREDO


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _tesoureiro(setup_data):
    return _headers(setup_data["tokens"]["congregacao1_area1"])


def _admin(setup_data):
    return _headers(setup_data["tokens"]["admin"])


def _evento(client, event_id, tipo, payload, segredo=SEGREDO):
    headers = {"X-Escola-Secret": segredo} if segredo is not None else {}
    return client.post(
        "/escola/integracao/eventos",
        json={"event_id": event_id, "type": tipo, "payload": payload},
        headers=headers,
    )


def _daqui(dias):
    return (datetime.date.today() + datetime.timedelta(days=dias)).isoformat()


def _seed_cobranca(client, *, aluno_id="aluno-1", matricula_id="mat-1",
                   cobranca_id="cob-1", curso="Teologia", valor=4158,
                   vencimento=None, nome="Aluno Fictício"):
    """Aluno -> matricula -> cobranca via eventos, como o Aletheia enviaria."""
    vencimento = vencimento or _daqui(30)
    r = _evento(client, f"evt-aluno-{aluno_id}", "aluno.upsert", {
        "external_id": aluno_id, "nome": nome,
        "contato": "5592000000000", "email": "aluno@exemplo.com", "status": "ativo",
    })
    assert r.status_code == 200, r.text
    r = _evento(client, f"evt-mat-{matricula_id}", "matricula.upsert", {
        "external_id": matricula_id, "aluno_id": aluno_id, "curso": curso,
        "trilha": curso, "status": "ativa", "inicio": _daqui(-10),
    })
    assert r.status_code == 200, r.text
    r = _evento(client, f"evt-cob-{cobranca_id}", "cobranca.upsert", {
        "external_id": cobranca_id, "matricula_id": matricula_id,
        "descricao": f"{curso} - parcela 1/12", "valor_centavos": valor,
        "vencimento": vencimento, "status": "pendente",
        "parcela_numero": 1, "parcela_total": 12,
    })
    assert r.status_code == 200, r.text
    return cobranca_id


# --- Segredo ---
def test_sem_segredo_configurado_recusa(client, db_session, monkeypatch):
    monkeypatch.delenv("ESCOLA_INTEGRATION_SECRET", raising=False)
    r = _evento(client, "evt-1", "aluno.upsert", {"external_id": "a1", "nome": "X"})
    assert r.status_code == 503


def test_segredo_errado_ou_ausente_recusa(client, db_session, escola_env):
    payload = {"external_id": "a1", "nome": "Aluno Fictício"}
    assert _evento(client, "evt-1", "aluno.upsert", payload, segredo="errado").status_code == 401
    assert _evento(client, "evt-1", "aluno.upsert", payload, segredo=None).status_code == 401
    assert db_session.query(models.EscolaAluno).count() == 0


# --- Upserts + idempotencia ---
def test_upserts_e_evento_idempotente(client, db_session, setup_data, escola_env):
    _seed_cobranca(client)

    # Reenvio identico do mesmo event_id: duplicado, sem duplicar registros.
    r = _evento(client, "evt-aluno-aluno-1", "aluno.upsert", {
        "external_id": "aluno-1", "nome": "Aluno Fictício",
        "contato": "5592000000000", "email": "aluno@exemplo.com", "status": "ativo",
    })
    assert r.status_code == 200
    assert r.json()["duplicado"] is True
    assert db_session.query(models.EscolaAluno).count() == 1
    assert db_session.query(models.EscolaCobranca).count() == 1

    # Novo evento atualiza o aluno (upsert), sem criar outro.
    r = _evento(client, "evt-aluno-2", "aluno.upsert", {
        "external_id": "aluno-1", "nome": "Aluno Fictício Atualizado",
        "contato": "5592111111111", "email": "novo@exemplo.com",
    })
    assert r.status_code == 200
    assert db_session.query(models.EscolaAluno).count() == 1

    r = client.get("/escola/alunos", headers=_tesoureiro(setup_data))
    assert r.status_code == 200
    alunos = r.json()
    assert len(alunos) == 1
    assert alunos[0]["nome"] == "Aluno Fictício Atualizado"
    assert alunos[0]["external_id"] == "aluno-1"

    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    assert r.status_code == 200
    cobranca = r.json()
    assert cobranca["valor_centavos"] == 4158
    assert cobranca["status"] == "pendente"
    assert cobranca["saldo_centavos"] == 4158
    assert cobranca["aluno"]["external_id"] == "aluno-1"
    assert cobranca["matricula"]["curso"] == "Teologia"
    assert cobranca["parcela_numero"] == 1 and cobranca["parcela_total"] == 12


def test_evento_invalido_nao_e_marcado_como_processado(client, db_session, escola_env):
    # Tipo desconhecido e valor invalido: 422.
    assert _evento(client, "evt-x", "aluno.apagar", {}).status_code == 422
    r = _evento(client, "evt-cob-ruim", "cobranca.upsert", {
        "external_id": "cob-x", "matricula_id": "mat-x", "valor_centavos": 0,
    })
    assert r.status_code == 422

    # Matricula de aluno desconhecido sem dados do aluno: 422 e o mesmo
    # event_id pode ser reenviado corrigido (nao ficou processado).
    payload = {"external_id": "mat-9", "aluno_id": "aluno-9", "curso": "Teologia"}
    assert _evento(client, "evt-mat-9", "matricula.upsert", payload).status_code == 422
    payload["nome"] = "Aluno Nove Fictício"
    payload["email"] = "nove@exemplo.com"
    r = _evento(client, "evt-mat-9", "matricula.upsert", payload)
    assert r.status_code == 200, r.text
    assert db_session.query(models.EscolaAluno).filter_by(external_id="aluno-9").count() == 1


# --- Pagamento/estorno via evento ---
def test_pagamento_e_estorno_via_evento(client, db_session, setup_data, escola_env):
    _seed_cobranca(client)
    payload = {
        "cobranca_id": "cob-1", "valor_centavos": 4158,
        "pago_em": "2026-12-07T10:00:00Z", "forma": "pix", "comprovante_ref": "comp-1",
    }
    r = _evento(client, "evt-pag-1", "pagamento.registrado", payload)
    assert r.status_code == 200, r.text
    # Duplicado nao cria segundo pagamento.
    r = _evento(client, "evt-pag-1", "pagamento.registrado", payload)
    assert r.json()["duplicado"] is True
    assert db_session.query(models.EscolaPagamento).count() == 1

    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    assert r.json()["status"] == "paga"
    assert r.json()["saldo_centavos"] == 0
    assert len(r.json()["pagamentos"]) == 1

    r = _evento(client, "evt-est-1", "pagamento.estornado", {"cobranca_id": "cob-1"})
    assert r.status_code == 200, r.text
    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    assert r.json()["status"] == "estornada"
    assert r.json()["pagamentos"][0]["status"] == "estornado"


# --- Pagamento/estorno/cancelamento locais ---
def test_pagamento_local_recibo_estorno_e_cancelamento(client, db_session, setup_data, escola_env):
    _seed_cobranca(client)
    headers = _tesoureiro(setup_data)

    # Pagamento parcial, depois o restante.
    r = client.post("/escola/cobrancas/cob-1/pagamento",
                    json={"valor_centavos": 2000, "forma": "pix"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["cobranca"]["status"] == "pendente"
    assert r.json()["cobranca"]["saldo_centavos"] == 2158
    assert r.json()["webhook"]["status"] == "nao_configurado"
    pagamento_id = r.json()["pagamento"]["id"]
    assert r.json()["pagamento"]["registrado_por_id"] is not None

    # Valor acima do saldo: 422.
    r = client.post("/escola/cobrancas/cob-1/pagamento",
                    json={"valor_centavos": 99999}, headers=headers)
    assert r.status_code == 422

    r = client.post("/escola/cobrancas/cob-1/pagamento", json={"forma": "pix"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["cobranca"]["status"] == "paga"
    assert r.json()["pagamento"]["valor_centavos"] == 2158

    # Recibo HTML do primeiro pagamento.
    r = client.get(f"/escola/pagamentos/{pagamento_id}/recibo", headers=headers)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Aluno Fictício" in r.text
    assert "R$ 20,00" in r.text

    # Estorno do ultimo pagamento: volta a pendente com saldo.
    r = client.post("/escola/cobrancas/cob-1/estorno", json={}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["pagamento"]["status"] == "estornado"
    assert r.json()["cobranca"]["status"] == "pendente"
    assert r.json()["cobranca"]["saldo_centavos"] == 2158

    # Cancelar com pagamento registrado: 409. Estorna o outro e cancela.
    assert client.post("/escola/cobrancas/cob-1/cancelar", headers=headers).status_code == 409
    assert client.post("/escola/cobrancas/cob-1/estorno", json={}, headers=headers).status_code == 200
    r = client.post("/escola/cobrancas/cob-1/cancelar", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["cobranca"]["status"] == "cancelada"
    # Cancelada nao aceita pagamento; cancelar de novo e idempotente.
    assert client.post("/escola/cobrancas/cob-1/pagamento", json={}, headers=headers).status_code == 409
    assert client.post("/escola/cobrancas/cob-1/cancelar", headers=headers).status_code == 200


# --- Autorizacao ---
def test_autorizacao_tesoureiro_admin_vs_dirigente(client, db_session, setup_data, escola_env):
    _seed_cobranca(client)
    denominacao = setup_data["denominacoes"]["denominacao1"]
    area = setup_data["areas"]["area1_denominacao1"]
    congregacao = setup_data["congregacoes"]["congregacao1_area1"]
    dirigente = crud.create_user(db_session, schemas.UsuarioCreate(
        email="dirigente-escola@exemplo.com", password="senha-teste-123",
        funcao="dirigente", denominacao_id=denominacao.id,
        area_id=area.id, congregacao_id=congregacao.id,
    ))
    token = security.create_access_token(
        data={"sub": dirigente.email, "funcao": dirigente.funcao},
        expires_delta=datetime.timedelta(minutes=30),
    )
    headers_dirigente = _headers(token)

    for metodo, url in [
        ("GET", "/escola/alunos"), ("GET", "/escola/cobrancas"),
        ("GET", "/escola/cobrancas/cob-1"), ("GET", "/escola/relatorios/resumo"),
    ]:
        assert client.request(metodo, url, headers=headers_dirigente).status_code == 403, url
    assert client.post("/escola/cobrancas/cob-1/pagamento", json={},
                       headers=headers_dirigente).status_code == 403
    assert client.post("/escola/cobrancas/cob-1/cancelar",
                       headers=headers_dirigente).status_code == 403

    # Tesoureiro e administrador podem; sem token, 401.
    assert client.get("/escola/alunos", headers=_tesoureiro(setup_data)).status_code == 200
    assert client.get("/escola/alunos", headers=_admin(setup_data)).status_code == 200
    assert client.get("/escola/alunos").status_code == 401


# --- Filtros e relatorio ---
def test_filtros_de_cobrancas(client, db_session, setup_data, escola_env):
    _seed_cobranca(client, cobranca_id="cob-futura", vencimento=_daqui(30))
    _seed_cobranca(client, aluno_id="aluno-2", matricula_id="mat-2",
                   cobranca_id="cob-vencida", vencimento=_daqui(-5), nome="Outra Aluna Fictícia")
    headers = _tesoureiro(setup_data)

    r = client.get("/escola/cobrancas", params={"status": "atrasada"}, headers=headers)
    assert [c["external_id"] for c in r.json()] == ["cob-vencida"]
    assert r.json()[0]["status"] == "atrasada"

    r = client.get("/escola/cobrancas", params={"status": "pendente"}, headers=headers)
    assert [c["external_id"] for c in r.json()] == ["cob-futura"]

    r = client.get("/escola/cobrancas", params={"aluno": "Outra Aluna"}, headers=headers)
    assert [c["external_id"] for c in r.json()] == ["cob-vencida"]

    r = client.get("/escola/cobrancas", params={"vencimento": _daqui(30)}, headers=headers)
    assert [c["external_id"] for c in r.json()] == ["cob-futura"]


def test_relatorio_resumo_por_curso(client, db_session, setup_data, escola_env):
    headers = _tesoureiro(setup_data)
    # Teologia: uma paga (10000), uma pendente futura (5000).
    _seed_cobranca(client, cobranca_id="cob-teo-1", curso="Teologia", valor=10000)
    _seed_cobranca(client, aluno_id="aluno-2", matricula_id="mat-2",
                   cobranca_id="cob-teo-2", curso="Teologia", valor=5000)
    # Grego: uma atrasada (3000), uma cancelada (9999, fora das contas).
    _seed_cobranca(client, aluno_id="aluno-3", matricula_id="mat-3",
                   cobranca_id="cob-gre-1", curso="Grego Koiné", valor=3000,
                   vencimento=_daqui(-3))
    _seed_cobranca(client, aluno_id="aluno-4", matricula_id="mat-4",
                   cobranca_id="cob-gre-2", curso="Grego Koiné", valor=9999)
    assert client.post("/escola/cobrancas/cob-teo-1/pagamento",
                       json={"forma": "pix"}, headers=headers).status_code == 200
    assert client.post("/escola/cobrancas/cob-gre-2/cancelar", headers=headers).status_code == 200

    r = client.get("/escola/relatorios/resumo", headers=headers)
    assert r.status_code == 200, r.text
    por_curso = {item["curso"]: item for item in r.json()["por_curso"]}
    assert por_curso["Teologia"]["recebido_centavos"] == 10000
    assert por_curso["Teologia"]["a_receber_centavos"] == 5000
    assert por_curso["Teologia"]["atrasado_centavos"] == 0
    assert por_curso["Grego Koiné"]["recebido_centavos"] == 0
    assert por_curso["Grego Koiné"]["a_receber_centavos"] == 0
    assert por_curso["Grego Koiné"]["atrasado_centavos"] == 3000
    totais = r.json()["totais"]
    assert totais["recebido_centavos"] == 10000
    assert totais["total_a_receber_centavos"] == 8000


# --- Webhook de volta ---
class _RespostaFake:
    def __init__(self, status_code=200, text="ok"):
        self.status_code = status_code
        self.text = text


def test_webhook_pagamento_e_estorno(client, db_session, setup_data, escola_env, monkeypatch):
    monkeypatch.setenv("ALETHEIA_API_URL", "https://aletheia.exemplo/")
    chamadas = []

    def fake_post(url, headers, body):
        chamadas.append({"url": url, "headers": headers, "body": body})
        return _RespostaFake()

    monkeypatch.setattr(escola, "_post_webhook", fake_post)
    _seed_cobranca(client)
    headers = _tesoureiro(setup_data)

    r = client.post("/escola/cobrancas/cob-1/pagamento",
                    json={"forma": "pix", "comprovante_ref": "comp-9"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["webhook"]["status"] == "enviado"
    assert len(chamadas) == 1
    chamada = chamadas[0]
    assert chamada["url"] == "https://aletheia.exemplo/api/secretaria/financeiro/webhook"
    assert chamada["headers"]["X-Financeiro-Secret"] == SEGREDO
    assert chamada["body"]["type"] == "pagamento.registrado"
    assert chamada["body"]["event_id"]
    assert chamada["body"]["payload"]["cobranca_id"] == "cob-1"
    assert chamada["body"]["payload"]["valor_centavos"] == 4158
    assert chamada["body"]["payload"]["forma"] == "pix"
    assert chamada["body"]["payload"]["comprovante_ref"] == "comp-9"
    assert chamada["body"]["payload"]["pago_em"]

    r = client.post("/escola/cobrancas/cob-1/estorno", json={}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["webhook"]["status"] == "enviado"
    assert len(chamadas) == 2
    assert chamadas[1]["body"]["type"] == "pagamento.estornado"
    assert chamadas[1]["body"]["event_id"] != chamadas[0]["body"]["event_id"]


def test_webhook_falha_nao_desfaz_pagamento_e_reenvia(client, db_session, setup_data, escola_env, monkeypatch):
    monkeypatch.setenv("ALETHEIA_API_URL", "https://aletheia.exemplo")

    def fake_erro(url, headers, body):
        raise RuntimeError("rede indisponível (fake)")

    monkeypatch.setattr(escola, "_post_webhook", fake_erro)
    _seed_cobranca(client)
    headers = _tesoureiro(setup_data)

    r = client.post("/escola/cobrancas/cob-1/pagamento", json={"forma": "pix"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["cobranca"]["status"] == "paga"  # pagamento local mantido
    assert r.json()["webhook"]["status"] == "erro"
    pagamento_id = r.json()["pagamento"]["id"]
    assert r.json()["pagamento"]["webhook_status"] == "erro"
    assert "rede indisponível" in r.json()["pagamento"]["webhook_erro"]

    # Reenvio manual com a rede de volta.
    monkeypatch.setattr(escola, "_post_webhook", lambda url, headers, body: _RespostaFake())
    r = client.post(f"/escola/pagamentos/{pagamento_id}/webhook/reenviar", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["webhook"]["status"] == "enviado"
    assert r.json()["pagamento"]["webhook_status"] == "enviado"
    assert r.json()["pagamento"]["webhook_tentativas"] == 2
    assert r.json()["pagamento"]["webhook_erro"] is None


def test_upsert_parcial_mantem_vinculos(client, db_session, setup_data, escola_env):
    _seed_cobranca(client)
    # Atualizacao de status sem repetir aluno/matricula: mantem os vinculos.
    r = _evento(client, "evt-mat-status", "matricula.upsert",
                {"external_id": "mat-1", "status": "trancada"})
    assert r.status_code == 200, r.text
    r = _evento(client, "evt-cob-venc", "cobranca.upsert",
                {"external_id": "cob-1", "vencimento": _daqui(60)})
    assert r.status_code == 200, r.text
    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    assert r.json()["matricula"]["status"] == "trancada"
    assert r.json()["matricula"]["curso"] == "Teologia"
    assert r.json()["aluno"]["external_id"] == "aluno-1"
    assert r.json()["valor_centavos"] == 4158
    assert r.json()["vencimento"] == _daqui(60)


def test_stripe_campos_e_certificado_bloqueado(client, db_session, setup_data, escola_env):
    """Stripe espelhado; inadimplencia bloqueia so o certificado."""
    _seed_cobranca(client, vencimento=_daqui(-1))
    r = _evento(client, "evt-mat-stripe", "matricula.upsert", {
        "external_id": "mat-1", "aluno_id": "aluno-1", "curso": "Teologia",
        "trilha": "Teologia", "status": "inadimplente",
        "stripe_customer_id": "cus_test_1",
        "stripe_subscription_id": "sub_test_1",
        "stripe_checkout_session_id": "cs_test_1",
        "stripe_checkout_status": "complete",
        "stripe_status": "past_due",
    })
    assert r.status_code == 200, r.text
    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    matricula = r.json()["matricula"]
    assert matricula["stripe_subscription_id"] == "sub_test_1"
    assert matricula["stripe_status"] == "past_due"
    assert matricula["certificado_bloqueado_financeiro"] is True
    assert matricula["saldo_atrasado_centavos"] == 4158

    r = _evento(client, "evt-pag-stripe", "pagamento.registrado", {
        "cobranca_id": "cob-1", "valor_centavos": 4158, "forma": "stripe",
        "comprovante_ref": "in_test_1", "stripe_invoice_id": "in_test_1",
        "stripe_payment_intent_id": "pi_test_1",
        "stripe_charge_id": "ch_test_1",
    })
    assert r.status_code == 200, r.text
    r = client.get("/escola/cobrancas/cob-1", headers=_tesoureiro(setup_data))
    pagamento = r.json()["pagamentos"][0]
    assert pagamento["forma"] == "stripe"
    assert pagamento["stripe_invoice_id"] == "in_test_1"
    assert pagamento["stripe_charge_id"] == "ch_test_1"
