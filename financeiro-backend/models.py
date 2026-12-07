import datetime
from sqlalchemy import create_engine, Column, Integer, String, Float, ForeignKey, Date, DateTime, Boolean, Index, Text # Importado Date e Boolean
from sqlalchemy.orm import relationship, sessionmaker
from database import Base

class Denominacao(Base):
    __tablename__ = 'denominacoes'
    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, unique=True, index=True, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    data_criacao = Column(Date, default=datetime.date.today, nullable=False)
    areas = relationship("AreaEclesiastica", back_populates="denominacao", cascade="all, delete-orphan")
    congregacoes = relationship("Congregacao", back_populates="denominacao", cascade="all, delete-orphan")
    usuarios = relationship("Usuario", back_populates="denominacao", cascade="all, delete-orphan")

class AreaEclesiastica(Base):
    __tablename__ = 'areas_eclesiasticas'
    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, nullable=False)
    denominacao_id = Column(Integer, ForeignKey('denominacoes.id'), nullable=False)
    denominacao = relationship("Denominacao", back_populates="areas")
    congregacoes = relationship("Congregacao", back_populates="area", cascade="all, delete-orphan")
    usuarios_responsavel = relationship("Usuario", back_populates="area_responsavel", cascade="all, delete-orphan")

class Congregacao(Base):
    __tablename__ = 'congregacoes'
    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, nullable=False)
    numero_co = Column(String, nullable=True)
    denominacao_id = Column(Integer, ForeignKey('denominacoes.id'), nullable=False)
    area_id = Column(Integer, ForeignKey('areas_eclesiasticas.id'), nullable=True)
    denominacao = relationship("Denominacao", back_populates="congregacoes")
    area = relationship("AreaEclesiastica", back_populates="congregacoes")
    meses = relationship("Mes", back_populates="congregacao", cascade="all, delete-orphan")
    usuarios = relationship("Usuario", back_populates="congregacao", cascade="all, delete-orphan")
    dizimistas = relationship("DizimistaOfertante", back_populates="congregacao", cascade="all, delete-orphan") # Novo relacionamento
    rendas = relationship("Renda", back_populates="congregacao", cascade="all, delete-orphan") # Novo relacionamento

class DizimistaOfertante(Base): # Novo Modelo
    __tablename__ = 'dizimistas_ofertantes'
    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, nullable=False)
    congregacao_id = Column(Integer, ForeignKey('congregacoes.id'), nullable=False)
    email = Column(String, nullable=True)
    telefone = Column(String, nullable=True)
    congregacao = relationship("Congregacao", back_populates="dizimistas")
    rendas = relationship("Renda", back_populates="dizimista_ofertante", cascade="all, delete-orphan") # Novo relacionamento

class ReciboPendente(Base):
    """Foto/pagina de recibo enviada para conferencia antes de virar Renda.

    Os recibos sao manuscritos, entao nao ha lancamento automatico: cada linha
    aqui e uma imagem aguardando digitacao+confirmacao do tesoureiro. O OCR
    (quando configurado) preenche `sugestao_ocr` apenas como ponto de partida.
    """
    __tablename__ = 'recibos_pendentes'
    id = Column(Integer, primary_key=True, index=True)
    congregacao_id = Column(Integer, ForeignKey('congregacoes.id'), nullable=False)
    semana_id = Column(Integer, ForeignKey('semanas.id'), nullable=False)
    arquivo = Column(String, nullable=False)  # caminho relativo dentro de data/recibos/
    pagina_origem = Column(Integer, nullable=True)  # pagina do PDF de origem (1-based)
    status = Column(String, nullable=False, default='pendente')  # pendente|confirmado
    renda_id = Column(Integer, ForeignKey('rendas.id'), nullable=True)
    sugestao_ocr = Column(String, nullable=True)  # JSON: {data, numero_recibo, nome, valor}
    arquivo_par = Column(String, nullable=True)  # imagem da 2a via pareada pelo numero_recibo
    sugestao_par = Column(String, nullable=True)  # JSON da leitura OCR da outra via pareada
    ocr_erro = Column(String, nullable=True)
    data_upload = Column(Date, default=datetime.date.today, nullable=False)
    congregacao = relationship("Congregacao")
    semana = relationship("Semana")
    renda = relationship("Renda")

class Renda(Base): # Novo Modelo
    __tablename__ = 'rendas'
    id = Column(Integer, primary_key=True, index=True)
    tipo = Column(String, nullable=False) # Ex: "Dízimo", "Oferta", "Culto de Oração", "Celebração"
    valor = Column(Float, nullable=False)
    data_registro = Column(Date, nullable=False) # Data em que a renda foi lançada/ocorrida
    numero_recibo = Column(String, nullable=True)
    observacao = Column(String, nullable=True)
    recibo_imagem = Column(String, nullable=True) # caminho relativo da foto do recibo em data/recibos/
    mensagem_enviada_em = Column(DateTime, nullable=True) # quando o agradecimento WhatsApp foi enviado
    metodo_pagamento = Column(String, nullable=False) # Ex: "Pix", "Espécie", "Transferência", "Cartão"
    congregacao_id = Column(Integer, ForeignKey('congregacoes.id'), nullable=False)
    semana_id = Column(Integer, ForeignKey('semanas.id'), nullable=False)
    dizimista_ofertante_id = Column(Integer, ForeignKey('dizimistas_ofertantes.id'), nullable=True) # Opcional
    congregacao = relationship("Congregacao", back_populates="rendas")
    semana = relationship("Semana", back_populates="rendas")
    dizimista_ofertante = relationship("DizimistaOfertante", back_populates="rendas")

class Usuario(Base):
    __tablename__ = 'usuarios'
    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, nullable=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    funcao = Column(String, nullable=False)
    telefone = Column(String, nullable=True)
    is_superuser = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    denominacao_id = Column(Integer, ForeignKey('denominacoes.id'), nullable=True)
    area_id = Column(Integer, ForeignKey('areas_eclesiasticas.id'), nullable=True)
    congregacao_id = Column(Integer, ForeignKey('congregacoes.id'), nullable=True)
    denominacao = relationship("Denominacao", back_populates="usuarios")
    area_responsavel = relationship("AreaEclesiastica", back_populates="usuarios_responsavel")
    congregacao = relationship("Congregacao", back_populates="usuarios")

# O indice parcial permite varios usuarios comuns, mas apenas um superusuario.
single_superuser_index = Index(
    "uq_usuarios_single_superuser",
    Usuario.is_superuser,
    unique=True,
    sqlite_where=Usuario.is_superuser.is_(True),
    postgresql_where=Usuario.is_superuser.is_(True),
)

class Mes(Base):
    __tablename__ = 'meses'
    id = Column(Integer, primary_key=True, index=True)
    congregacao_id = Column(Integer, ForeignKey('congregacoes.id'), nullable=False)
    nome = Column(String, index=True, nullable=False)
    saldo_inicial = Column(Float, default=0.0)
    saldo_final = Column(Float, default=0.0)
    fechado = Column(Boolean, default=False) # Novo campo para indicar se o mês está fechado
    congregacao = relationship("Congregacao", back_populates="meses")
    semanas = relationship("Semana", back_populates="mes", cascade="all, delete-orphan")

class Semana(Base):
    __tablename__ = 'semanas'
    id = Column(Integer, primary_key=True, index=True)
    numero = Column(Integer, nullable=False)
    mes_id = Column(Integer, ForeignKey('meses.id'))
    data_inicio = Column(String, nullable=True)
    data_fim = Column(String, nullable=True)
    saldo_inicial_semana = Column(Float, default=0.0)
    renda_semanal = Column(Float, default=0.0, nullable=True) # Alterado para nullable=True e será calculado
    comissao = Column(Float, default=0.0)
    saldo_final_semana = Column(Float, default=0.0)
    mes = relationship("Mes", back_populates="semanas")
    despesas = relationship("Despesa", back_populates="semana", cascade="all, delete-orphan")
    rendas = relationship("Renda", back_populates="semana", cascade="all, delete-orphan") # Novo relacionamento

class Despesa(Base):
    __tablename__ = 'despesas'
    id = Column(Integer, primary_key=True, index=True)
    descricao = Column(String, nullable=False)
    valor = Column(Float, nullable=False)
    data_registro = Column(Date, nullable=True) # Adicionado data_registro na despesa
    # Novo campo: indica se a despesa deve ser gerada automaticamente nas próximas semanas
    recorrente = Column(Boolean, default=False, nullable=False)
        # Periodicidade aceita: "semanal", "quinzenal", "mensal"
    periodicidade = Column(String, nullable=True)
    semana_id = Column(Integer, ForeignKey('semanas.id'))
    semana = relationship("Semana", back_populates="despesas")

# --- Escola de Teologia (integracao com o Aletheia) ---
# Tabelas novas e isoladas: nao alteram comissao/OCR/recibos. Os ids externos
# sao os ids do Aletheia (guardados como texto para aceitar id numerico ou UUID).
# Valores monetarios sao sempre inteiros em centavos.

def _utcnow():
    """Agora em UTC, sem tzinfo (o SQLite nao guarda fuso de forma confiavel)."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class EscolaAluno(Base):
    __tablename__ = 'escola_alunos'
    id = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, unique=True, index=True, nullable=False)
    nome = Column(String, nullable=False)
    contato = Column(String, nullable=True)  # telefone/WhatsApp
    email = Column(String, nullable=True, index=True)
    status = Column(String, nullable=False, default='ativo')
    criado_em = Column(DateTime, default=_utcnow, nullable=False)
    atualizado_em = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    matriculas = relationship("EscolaMatricula", back_populates="aluno", cascade="all, delete-orphan")


class EscolaMatricula(Base):
    __tablename__ = 'escola_matriculas'
    id = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, unique=True, index=True, nullable=False)
    aluno_id = Column(Integer, ForeignKey('escola_alunos.id'), nullable=False, index=True)
    curso = Column(String, nullable=True, index=True)
    trilha = Column(String, nullable=True)
    status = Column(String, nullable=False, default='ativa')
    # Vinculo Stripe da Escola (assinatura mensal; inadimplencia bloqueia
    # so o certificado no Aletheia, nunca o estudo do aluno).
    stripe_customer_id = Column(String, nullable=True, index=True)
    stripe_subscription_id = Column(String, nullable=True, index=True)
    stripe_checkout_session_id = Column(String, nullable=True)
    stripe_checkout_status = Column(String, nullable=True)
    stripe_status = Column(String, nullable=True)
    inicio = Column(Date, nullable=True)
    fim = Column(Date, nullable=True)
    criado_em = Column(DateTime, default=_utcnow, nullable=False)
    atualizado_em = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    aluno = relationship("EscolaAluno", back_populates="matriculas")
    cobrancas = relationship("EscolaCobranca", back_populates="matricula", cascade="all, delete-orphan")


class EscolaCobranca(Base):
    __tablename__ = 'escola_cobrancas'
    id = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, unique=True, index=True, nullable=False)
    matricula_id = Column(Integer, ForeignKey('escola_matriculas.id'), nullable=False, index=True)
    descricao = Column(String, nullable=True)
    valor_centavos = Column(Integer, nullable=False)
    vencimento = Column(Date, nullable=True, index=True)
    # pendente|paga|atrasada|cancelada|estornada
    # ("atrasada" tambem e derivada na leitura: pendente com vencimento passado)
    status = Column(String, nullable=False, default='pendente', index=True)
    parcela_numero = Column(Integer, nullable=True)
    parcela_total = Column(Integer, nullable=True)
    atualizado_por_id = Column(Integer, ForeignKey('usuarios.id'), nullable=True)
    criado_em = Column(DateTime, default=_utcnow, nullable=False)
    atualizado_em = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    matricula = relationship("EscolaMatricula", back_populates="cobrancas")
    pagamentos = relationship("EscolaPagamento", back_populates="cobranca", cascade="all, delete-orphan")
    atualizado_por = relationship("Usuario")


class EscolaPagamento(Base):
    __tablename__ = 'escola_pagamentos'
    id = Column(Integer, primary_key=True, index=True)
    cobranca_id = Column(Integer, ForeignKey('escola_cobrancas.id'), nullable=False, index=True)
    valor_centavos = Column(Integer, nullable=False)
    pago_em = Column(DateTime, nullable=False, default=_utcnow)
    forma = Column(String, nullable=True)  # pix, cartao, boleto, especie, manual, stripe...
    comprovante_ref = Column(String, nullable=True)
    stripe_invoice_id = Column(String, nullable=True, index=True)
    stripe_payment_intent_id = Column(String, nullable=True)
    stripe_charge_id = Column(String, nullable=True)
    status = Column(String, nullable=False, default='registrado', index=True)  # registrado|estornado
    # event_id do Aletheia quando o pagamento veio por evento (idempotencia extra)
    external_event_id = Column(String, unique=True, nullable=True)
    registrado_por_id = Column(Integer, ForeignKey('usuarios.id'), nullable=True)
    estornado_em = Column(DateTime, nullable=True)
    estornado_por_id = Column(Integer, ForeignKey('usuarios.id'), nullable=True)
    # Webhook de volta para o Aletheia (pagamento/estorno registrado localmente).
    # Falha aqui nunca desfaz o pagamento: fica registrado para reenvio manual.
    webhook_status = Column(String, nullable=True)  # nao_configurado|pendente|enviado|erro
    webhook_event_id = Column(String, nullable=True)
    webhook_erro = Column(Text, nullable=True)
    webhook_tentativas = Column(Integer, nullable=False, default=0)
    webhook_enviado_em = Column(DateTime, nullable=True)
    criado_em = Column(DateTime, default=_utcnow, nullable=False)
    atualizado_em = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    cobranca = relationship("EscolaCobranca", back_populates="pagamentos")
    registrado_por = relationship("Usuario", foreign_keys=[registrado_por_id])
    estornado_por = relationship("Usuario", foreign_keys=[estornado_por_id])


class EscolaEventoProcessado(Base):
    """Eventos recebidos do Aletheia, para idempotencia por event_id."""
    __tablename__ = 'escola_eventos_processados'
    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(String, unique=True, index=True, nullable=False)
    type = Column(String, nullable=False, index=True)
    payload = Column(Text, nullable=False)  # JSON original do payload
    status = Column(String, nullable=False, default='processado')
    recebido_em = Column(DateTime, default=_utcnow, nullable=False)
