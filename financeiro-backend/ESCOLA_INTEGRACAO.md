# Integração Financeiro ↔ Escola de Teologia do Aletheia

O Aletheia é a fonte dos cadastros e das cobranças da Escola (curso livre;
preços de referência: Teologia R$ 499 em 12 ciclos mensais Stripe —
assinatura mensal, **não é parcelamento no cartão** — e idiomas
R$ 49,99/mês; quem calcula e envia os valores é o Aletheia).

**Regra financeira (Aldair, 2026-12-07):** atraso/inadimplência **não
bloqueia o aluno** na Escola; bloqueia somente a emissão/download do
certificado até a regularização. O Financeiro apenas espelha
matrículas/cobrancas/pagamentos e expõe
`certificado_bloqueado_financeiro`/`saldo_atrasado_centavos` na
matrícula; quem aplica a regra é o Aletheia. Stripe é o provedor da
Escola: pagamentos/estornos Stripe chegam como
`pagamento.registrado`/`pagamento.estornado` com `forma: "stripe"` e
campos `stripe_invoice_id`/`stripe_payment_intent_id`/
`stripe_charge_id`; o vínculo da assinatura vem em `matricula.upsert`
(`stripe_customer_id`, `stripe_subscription_id`,
`stripe_checkout_session_id`, `stripe_checkout_status`,
`stripe_status`). Nenhuma cobrança live é criada por este módulo. O Financeiro guarda alunos,
matrículas, cobranças e pagamentos em tabelas próprias (`escola_*`), sem
alterar comissão/OCR/recibos existentes. Valores são sempre **inteiros em
centavos** (`valor_centavos`).

## Variáveis de ambiente

| Variável | Obrigatória | Uso |
|---|---|---|
| `ESCOLA_INTEGRATION_SECRET` | Sim, para a integração | Segredo compartilhado. O Aletheia envia em `X-Escola-Secret`; o Financeiro devolve o webhook com `X-Financeiro-Secret`. Sem ela, `POST /escola/integracao/eventos` responde `503` (recusa). |
| `ALETHEIA_API_URL` | Para o webhook de volta | Base da API do Aletheia, ex.: `https://api.aletheia.ia.br` (sem barra final). |

Gere o segredo com `python -c "import secrets; print(secrets.token_hex(32))"`
e configure o **mesmo** valor nos dois lados. Nunca commite o valor real.

## Entrada: eventos do Aletheia

`POST /escola/integracao/eventos` com header `X-Escola-Secret: <segredo>`
(comparação em tempo constante). Body:

```json
{
  "event_id": "evt-unico-do-aletheia",
  "type": "cobranca.upsert",
  "payload": { "...": "..." }
}
```

Tipos: `aluno.upsert`, `matricula.upsert`, `cobranca.upsert`,
`pagamento.registrado`, `pagamento.estornado`.

**Idempotência:** `event_id` é único (`escola_eventos_processados`).
Reenviar o mesmo evento (mesmo `type` e `payload`) responde
`{"ok": true, "status": "duplicado", "duplicado": true}` sem reaplicar.
Reusar `event_id` com outro `type`/`payload` responde `409`. Evento que
falha na validação (`422`) **não** é marcado como processado: pode ser
corrigido e reenviado com o mesmo `event_id`. Sucesso responde
`{"ok": true, "status": "processado", "duplicado": false, "resultado": {...}}`.
Segredo ausente/errado: `401`. Sem segredo configurado no servidor: `503`.

### Payloads

Ids externos são os ids do Aletheia (número ou texto; guardados como texto).
Os nomes abaixo são os canônicos; aliases aceitos entre parênteses.

`aluno.upsert`:

```json
{"external_id": "aluno-123", "nome": "Nome do Aluno",
 "contato": "5592999999999", "email": "aluno@exemplo.com", "status": "ativo"}
```

(`aluno_id`/`id` no lugar de `external_id`; `telefone`/`whatsapp` no lugar de
`contato`. `nome` é obrigatório na criação; em atualização, campos ausentes
são mantidos.)

`matricula.upsert`:

```json
{"external_id": "mat-123", "aluno_id": "aluno-123", "curso": "Teologia",
 "trilha": "Teologia", "status": "ativa", "inicio": "2027-01-10", "fim": null,
 "stripe_customer_id": "cus_...", "stripe_subscription_id": "sub_...",
 "stripe_checkout_session_id": "cs_...", "stripe_checkout_status": "complete",
 "stripe_status": "active"}
```

Se o aluno ainda não existir, ele é criado junto quando o payload trouxer
`nome`/`contato`/`email` do aluno (ou objeto `aluno` aninhado); senão o
evento responde `422` e pode ser reenviado depois do `aluno.upsert`.

`cobranca.upsert`:

```json
{"external_id": "cob-123", "matricula_id": "mat-123",
 "descricao": "Teologia - parcela 1/12", "valor_centavos": 4158,
 "vencimento": "2027-02-10", "status": "pendente",
 "parcela_numero": 1, "parcela_total": 12}
```

Status aceitos: `pendente`, `paga`, `atrasada`, `cancelada`, `estornada`
(sinônimos como `pago`/`vencida` também). `atrasada` é derivada na leitura:
cobrança `pendente` com vencimento passado aparece como `atrasada`.
Matrícula/aluno inexistentes são criados junto se o payload for
autossuficiente (ids + nome do aluno + curso); senão `422` reenviável.
Fallback: `valor` em reais é aceito se `valor_centavos` não vier.

`pagamento.registrado`:

```json
{"cobranca_id": "cob-123", "valor_centavos": 4158,
 "pago_em": "2027-02-09T14:30:00Z", "forma": "stripe",
 "comprovante_ref": "in_...", "stripe_invoice_id": "in_...",
 "stripe_payment_intent_id": "pi_...", "stripe_charge_id": "ch_..."}
```

Cria o pagamento e marca a cobrança `paga` quando os pagamentos registrados
cobrem o valor (pagamento parcial mantém `pendente`/`atrasada` com saldo).
`valor_centavos` ausente assume o saldo. Cobrança desconhecida sem dados
para criá-la: `422` reenviável.

`pagamento.estornado`:

```json
{"cobranca_id": "cob-123"}
```

Estorna o pagamento registrado mais recente da cobrança (ou o indicado por
`pagamento_id`). Sem pagamento registrado, registra um pagamento já
`estornado` para auditoria. Cobrança sem pagamento registrado restante fica
`estornada`.

Eventos de pagamento/estorno vindos do Aletheia **não** geram webhook de
volta (evita loop).

## Saída: webhook para o Aletheia

Ao registrar pagamento ou estorno **localmente** (endpoints abaixo), se
`ALETHEIA_API_URL` e `ESCOLA_INTEGRATION_SECRET` estiverem configuradas, o
Financeiro envia:

```
POST {ALETHEIA_API_URL}/api/secretaria/financeiro/webhook
X-Financeiro-Secret: <segredo>
{"event_id": "<uuid>", "type": "pagamento.registrado",
 "payload": {"cobranca_id": "cob-123", "valor_centavos": 4158,
             "pago_em": "2027-02-09T14:30:00Z", "forma": "pix",
             "comprovante_ref": "ref-externa"}}
```

`type` é `pagamento.registrado` ou `pagamento.estornado` (no estorno,
`pago_em` é o momento do estorno). O `event_id` é gerado pelo Financeiro e
fica gravado no pagamento: reenvios usam o mesmo `event_id`, então o
Aletheia pode deduplicar.

**Falha de webhook nunca desfaz o pagamento local.** O resultado fica em
`escola_pagamentos`: `webhook_status`
(`nao_configurado`/`pendente`/`enviado`/`erro`), `webhook_erro`,
`webhook_tentativas`, `webhook_enviado_em`. Reenvio manual:
`POST /escola/pagamentos/{id}/webhook/reenviar` (autenticado, ver abaixo).
Sem as envs configuradas, o pagamento é registrado normalmente com
`webhook_status = nao_configurado`.

## Consulta e operação (usuário logado)

Autenticação JWT existente (`Authorization: Bearer <token>`). Só usuários
com função **`administrador`** ou **`tesoureiro`**, ou superuser, acessam;
qualquer outro papel (ex.: `dirigente`) recebe `403`. Sem token: `401`.

| Método e rota | Descrição |
|---|---|
| `GET /escola/alunos?status=&busca=&limit=&offset=` | Lista alunos (busca em nome/email/contato/external_id). |
| `GET /escola/cobrancas?status=&vencimento=&vencimento_de=&vencimento_ate=&aluno=&aluno_external_id=&curso=&limit=&offset=` | Lista cobranças com aluno/matrícula, `valor_pago_centavos` e `saldo_centavos`. `status=atrasada` inclui pendentes vencidas; `status=pendente` exclui vencidas. |
| `GET /escola/cobrancas/{external_id}` | Detalhe da cobrança com `pagamentos`. |
| `POST /escola/cobrancas/{external_id}/pagamento` | Registra pagamento. Body opcional: `{"valor_centavos", "pago_em", "forma", "comprovante_ref"}`; sem valor, paga o saldo. Valor acima do saldo: `422`. Cobrança paga/cancelada/estornada: `409`. Dispara o webhook. |
| `POST /escola/cobrancas/{external_id}/estorno` | Estorna o pagamento registrado mais recente (ou `{"pagamento_id": ...}`). Sem pagamento registrado: `409`. Dispara o webhook. |
| `POST /escola/cobrancas/{external_id}/cancelar` | Cancela cobrança sem pagamento registrado (com pagamento: `409`, estorne antes). Idempotente se já cancelada. Não dispara webhook (o contrato só prevê pagamento/estorno). |
| `GET /escola/relatorios/resumo` | Totais em centavos por curso e geral: `recebido_centavos`, `a_receber_centavos` (pendente não vencido), `atrasado_centavos`, `total_a_receber_centavos` (soma dos dois) e contagens. Canceladas/estornadas fora do a receber/atrasado; cobrança marcada `paga` pelo Aletheia sem pagamento local conta como recebida pelo valor dela. |
| `GET /escola/pagamentos/{id}/recibo` | Recibo simples em HTML (marca `ESTORNADO` quando for o caso). |
| `POST /escola/pagamentos/{id}/webhook/reenviar` | Reenvia o webhook daquele pagamento (mesmo `event_id`). |

Auditoria mínima: `criado_em`/`atualizado_em` em todas as tabelas da Escola;
`registrado_por_id`/`estornado_por_id` no pagamento e `atualizado_por_id`
na cobrança quando a ação é de um usuário logado.

## Tabelas e migração

Tabelas novas (nenhuma tabela existente é alterada): `escola_alunos`,
`escola_matriculas`, `escola_cobrancas`, `escola_pagamentos`,
`escola_eventos_processados` — modelos em `models.py`, lógica em `escola.py`.

Migração leve no padrão atual: `main.py` já roda
`Base.metadata.create_all` na subida (cria as tabelas novas em banco
existente) e `migrations.apply_migrations()` (adiciona colunas futuras).
Não há script de migração manual para esta entrega.

## Deploy / operação

1. Definir `ESCOLA_INTEGRATION_SECRET` (mesmo valor no Aletheia) e
   `ALETHEIA_API_URL` no `.env` do backend Financeiro.
2. Subir o backend atualizado (as tabelas `escola_*` são criadas na subida).
3. Conferir com um evento de teste fictício e depois com o Aletheia:
   `aluno.upsert` → `matricula.upsert` → `cobranca.upsert`, e um pagamento
   local conferindo `webhook_status = enviado` no detalhe da cobrança.
4. Rotina: pagamentos com `webhook_status = erro` aparecem no detalhe da
   cobrança (`GET /escola/cobrancas/{external_id}`); reenviar com
   `POST /escola/pagamentos/{id}/webhook/reenviar` após corrigir a causa.
5. Troca do segredo: atualizar os dois lados juntos; eventos durante a
   janela de troca recebem `401` e devem ser reenviados pelo Aletheia.

## Limitações conhecidas

- Sem tela no frontend nesta entrega (só API).
- Cancelamento local não avisa o Aletheia (contrato de webhook só tem
  pagamento/estorno); o Aletheia continua fonte das cobranças e um
  `cobranca.upsert` posterior pode reabrir/alterar a cobrança.
- Estorno local sem `pagamento_id` estorna só o pagamento mais recente;
  pagamentos parciais múltiplos precisam de estornos repetidos ou por id.
- Sem fila/retry automático de webhook: falha fica registrada para reenvio
  manual.
