"""Recorte por logo + parser da transcrição do GLM-OCR local."""
import io

from PIL import Image, ImageDraw

import parser_recibo
import recorte_recibos


def _folha_com_recibos(n=4):
    """Folha A4 com recibos deitados (logo embaixo à esquerda), como o scan."""
    img = Image.new("RGB", (1234, 1753), "white")
    d = ImageDraw.Draw(img)
    posicoes = [(35, 680), (717, 675), (32, 1596), (712, 1555)][:n]
    for lx, ly in posicoes:
        d.rectangle([lx - 35, ly - 680, lx + 580, ly + 105], fill=(205, 232, 238))
        d.rectangle([lx, ly, lx + 103, ly + 78], fill=(220, 20, 30))
    saida = io.BytesIO()
    img.save(saida, format="PNG")
    return saida.getvalue()


def test_detecta_quatro_recibos_e_gira_em_pe():
    recortes = recorte_recibos.detectar_recibos(_folha_com_recibos(4))
    assert len(recortes) == 4
    for r in recortes:
        assert r["rotacao_graus"] == 90
        assert r["largura_px"] > r["altura_px"]  # em pé: paisagem
        ymin, xmin, ymax, xmax = r["box_2d"]
        assert 0 <= ymin < ymax <= 1000 and 0 <= xmin < xmax <= 1000


def test_sem_logo_devolve_imagem_inteira():
    img = Image.new("RGB", (800, 600), "white")
    saida = io.BytesIO()
    img.save(saida, format="PNG")
    recortes = recorte_recibos.detectar_recibos(saida.getvalue())
    assert len(recortes) == 1
    assert recortes[0]["rotacao_graus"] == 0


TRANSCRICAO = """Igreja Evangélica Assembleia de Deus no Amazonas
Rua Duque de Caxias, 340 - Centro
Manaus - Amazonas - CEP: 69.020-140
Fone: (92) 3234-8804
Congregação: Amazonino Mendes 09
Casa de Oração nº 251
Área: 179 Manaus/AM
RECIBO DE RECEITA
Valor da Contribuição R$ 150,00
311800
[ ] Dízimo [X] Oferta
Contribuinte: Paula de Jesus
Importância Supra de: (cento e cinquenta reais)
Manaus/AM, 01 de novembro de 2026
Assinatura do Tesoureiro(a)"""


def test_parser_campos_completos():
    dados = parser_recibo.parse_transcricao(TRANSCRICAO, 2026)
    assert dados["numero_recibo"] == "311800"
    assert dados["valor"] == 150.0
    assert dados["nome"] == "Paula de Jesus"
    assert dados["tipo"] == "Oferta"
    assert dados["data"] == "2026-11-01"
    assert dados["congregacao_numero"] == "9"
    assert dados["casa_oracao_numero"] == "251"
    assert dados["area_numero"] == "179"
    assert dados["divergencia_valor"] is False


def test_parser_divergencia_numero_extenso():
    texto = TRANSCRICAO.replace("R$ 150,00", "75.00").replace(
        "cento e cinquenta reais", "vinte e cinco reais")
    dados = parser_recibo.parse_transcricao(texto, 2026)
    assert dados["valor"] == 75.0
    assert dados["divergencia_valor"] is True


def test_valor_por_extenso():
    assert parser_recibo.valor_por_extenso("quinhentos reais") == 500.0
    assert parser_recibo.valor_por_extenso("dezessete reais") == 17.0
    assert parser_recibo.valor_por_extenso(
        "quarenta e um reais e oito centavos") == 41.08
    assert parser_recibo.valor_por_extenso("mil e duzentos reais") == 1200.0
    assert parser_recibo.valor_por_extenso("ilegivel") is None
