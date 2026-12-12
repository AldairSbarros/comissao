"""Detecção e recorte de recibos numa folha/foto, sem modelo de visão.

O GLM-OCR local é motor de transcrição: extrair JSON da folha inteira
reprovou no teste real (1 recibo por folha, eco do prompt). O caminho é
recortar cada recibo, girar em pé e transcrever um por um.

Âncora de detecção: o logo vermelho da IEADAM impresso em cada recibo.
A geometria do formulário é fixa (logo num canto, recibo ~6x a largura
do logo por ~7,8x), então da caixa do logo derivamos a caixa do recibo
e a rotação necessária para deixá-lo em pé (logo no canto superior
esquerdo). Sem logo detectável, cai para bandas de papel (XY-cut) e,
em último caso, a imagem inteira como um único recibo.

Só Pillow + stdlib: nada sai do servidor e nenhuma dependência nova.
"""
import io
import logging

logger = logging.getLogger(__name__)

# Geometria do formulário em múltiplos da caixa do logo (medida nas
# folhas escaneadas de novembro/2026, 150 DPI: logo ~103x78 px,
# recibo ~615x800 px deitado na folha).
_LARGURA_RECIBO = 6.1   # x largura do logo
_COMPRIMENTO_RECIBO = 7.9  # x largura do logo (eixo longo)
_MARGEM_LOGO = 0.55     # x largura do logo, do logo à borda curta


def _componentes_vermelhos(img) -> list[tuple[float, float, float, float]]:
    """Caixas (x0,y0,x1,y1) dos blocos vermelhos do tamanho de um logo."""
    w, h = img.size
    escala = min(1.0, 900 / w) if w else 1.0
    pequena = img.resize((max(1, int(w * escala)), max(1, int(h * escala))))
    largura, altura = pequena.size
    px = pequena.load()
    mascara = bytearray(largura * altura)
    for y in range(altura):
        base = y * largura
        for x in range(largura):
            r, g, b = px[x, y][:3]
            if r > 110 and r - g > 55 and r - b > 35:
                mascara[base + x] = 1
    visto = bytearray(largura * altura)
    caixas = []
    for i in range(largura * altura):
        if not mascara[i] or visto[i]:
            continue
        pilha = [i]
        visto[i] = 1
        min_x = max_x = i % largura
        min_y = max_y = i // largura
        area = 0
        while pilha:
            j = pilha.pop()
            area += 1
            x, y = j % largura, j // largura
            min_x, max_x = min(min_x, x), max(max_x, x)
            min_y, max_y = min(min_y, y), max(max_y, y)
            for nb in (j - 1, j + 1, j - largura, j + largura):
                if 0 <= nb < largura * altura and mascara[nb] and not visto[nb] \
                        and abs(nb % largura - x) <= 1:
                    visto[nb] = 1
                    pilha.append(nb)
        bw, bh = max_x - min_x + 1, max_y - min_y + 1
        # Logo: bloco cheio, proporção ~1,3 (aceita 0,6–2,2 p/ foto torta),
        # área entre 0,08% e 3% da página.
        if 0.0008 * largura * altura < area < 0.03 * largura * altura \
                and 0.6 < bw / bh < 2.2 and area > 0.45 * bw * bh:
            caixas.append(tuple(v / escala for v in (min_x, min_y, max_x, max_y)))
    return caixas


def _ordenar_leitura(caixas):
    """Ordena por linhas (tolerância de meia altura de recibo) e depois x."""
    if not caixas:
        return caixas
    tol = max(60.0, 2.5 * (caixas[0][3] - caixas[0][1]))
    linhas: list[list] = []
    for caixa in sorted(caixas, key=lambda c: (c[1], c[0])):
        for linha in linhas:
            if abs(caixa[1] - linha[0][1]) <= tol:
                linha.append(caixa)
                break
        else:
            linhas.append([caixa])
    ordenadas = []
    for linha in linhas:
        ordenadas.extend(sorted(linha, key=lambda c: c[0]))
    return ordenadas


def _mascara_papel(img):
    """Mascara (bytearray, largura, altura, escala) do papel/tinta nao-branco."""
    w, h = img.size
    escala = min(1.0, 900 / w) if w else 1.0
    pequena = img.resize((max(1, int(w * escala)), max(1, int(h * escala))))
    largura, altura = pequena.size
    px = pequena.load()
    mascara = bytearray(largura * altura)
    for y in range(altura):
        base = y * largura
        for x in range(largura):
            r, g, b = px[x, y][:3]
            if max(r, g, b) - min(r, g, b) > 25 or (r + g + b) / 3 < 205:
                mascara[base + x] = 1
    return mascara, largura, altura, escala


def _extensoes(logo, mascara, largura, altura, escala):
    """Quanto o papel se estende p/ cima/baixo/esquerda/direita do logo."""
    cx = int((logo[0] + logo[2]) / 2 * escala)
    cy = int((logo[1] + logo[3]) / 2 * escala)
    tolerancia = max(4, int(0.02 * max(largura, altura)))

    def raio(dx, dy):
        x, y, dist, buraco = cx, cy, 0, 0
        while 0 <= x + dx < largura and 0 <= y + dy < altura:
            x, y = x + dx, y + dy
            # faixa de 5 px perpendicular p/ nao tropecar em linha branca
            cheio = any(
                0 <= x + (dy * k) < largura and 0 <= y + (dx * k) < altura
                and mascara[(y + dx * k) * largura + x + dy * k]
                for k in (-2, -1, 0, 1, 2))
            if cheio:
                dist += 1
                buraco = 0
            else:
                buraco += 1
                if buraco > tolerancia:
                    break
        return dist / escala

    return raio(0, -1), raio(0, 1), raio(-1, 0), raio(1, 0)


def _rotacao_do_logo(logo, extensoes):
    """Graus horarios p/ por em pe, pelo logo (gira com o recibo) e extensoes."""
    lx, ly, rx, ry = logo
    cima, baixo, esquerda, direita = extensoes
    if rx - lx >= ry - ly:  # logo paisagem: recibo deitado
        if cima >= baixo:
            return 90 if direita >= esquerda else 270
        return 270 if direita >= esquerda else 90
    if direita >= esquerda:
        return 0 if baixo >= cima else 180
    return 180 if baixo >= cima else 0


def _caixa_recibo(logo, largura_pag, altura_pag, extensoes=None, rot=None):
    """(box_px, rotacao_graus_horario) a partir da caixa do logo."""
    lx, ly, rx, ry = logo
    # Unidade geometrica: lado maior do logo (ele gira com o recibo).
    unidade = max(rx - lx, ry - ly)
    larg = _LARGURA_RECIBO * unidade
    comp = _COMPRIMENTO_RECIBO * unidade
    margem = _MARGEM_LOGO * unidade
    if rot is None:
        if extensoes is None:
            extensoes = (ly, altura_pag - ry, lx, largura_pag - rx)
        rot = _rotacao_do_logo(logo, extensoes)
    if rot == 90:      # logo embaixo a esquerda
        box = (lx - margem, ry + margem - comp, lx - margem + larg, ry + margem)
    elif rot == 270:   # logo em cima a direita
        box = (rx + margem - larg, ly - margem, rx + margem, ly - margem + comp)
    elif rot == 180:   # logo embaixo a direita
        box = (rx + margem - comp, ry + margem - larg, rx + margem, ry + margem)
    else:              # 0: logo em cima a esquerda
        box = (lx - margem, ly - margem, lx - margem + comp, ly - margem + larg)
    x0, y0, x1, y1 = box
    box = (max(0.0, x0), max(0.0, y0),
           min(float(largura_pag), x1), min(float(altura_pag), y1))
    return box, rot

def _limitar_vizinhos(recortes):
    """Impede a caixa de um recibo de invadir a caixa estimada do vizinho."""
    for i, (box, rot) in enumerate(recortes):
        x0, y0, x1, y1 = box
        for j, (outra, _) in enumerate(recortes):
            if i == j:
                continue
            ox0, oy0, ox1, oy1 = outra
            # Vizinho à direita na mesma faixa vertical: corta no início dele.
            if ox0 > x0 and oy0 < y1 and oy1 > y0 and ox0 < x1:
                x1 = min(x1, ox0 - 4)
            if oy0 > y0 and ox0 < x1 and ox1 > x0 and oy0 < y1:
                y1 = min(y1, oy0 - 4)
        recortes[i] = ((x0, y0, max(x1, x0 + 10), max(y1, y0 + 10)), rot)
    return recortes


def detectar_recibos(imagem_bytes: bytes) -> list[dict]:
    """Detecta recibos e devolve [{box_2d, rotacao_graus, imagem_png}].

    box_2d normalizado 0..1000 [ymin, xmin, ymax, xmax] na imagem
    original; imagem_png já recortada e girada em pé, pronta p/ o OCR.
    Sem detecção confiável, devolve a imagem inteira como 1 recibo.
    """
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(imagem_bytes)) as aberta:
            img = ImageOps.exif_transpose(aberta).convert("RGB")
    except Exception:
        return [{"box_2d": [0, 0, 1000, 1000], "rotacao_graus": 0,
                 "imagem_png": imagem_bytes, "largura_px": 0, "altura_px": 0}]
    largura, altura = img.size

    logos = _ordenar_leitura(_componentes_vermelhos(img))
    recortes = []
    if logos:
        mascara, ml, ma, escala = _mascara_papel(img)
        extensoes = [_extensoes(logo, mascara, ml, ma, escala) for logo in logos]
        rotacoes = [_rotacao_do_logo(logo, ext) for logo, ext in zip(logos, extensoes)]
        if len(logos) >= 3:
            # Folha escaneada: todos os recibos na mesma orientacao.
            # Recibo encostado no vizinho confunde a extensao lateral;
            # o voto da maioria corrige.
            maioria = max(set(rotacoes), key=rotacoes.count)
            if rotacoes.count(maioria) >= 2:
                rotacoes = [maioria] * len(logos)
        recortes = [
            _caixa_recibo(logo, largura, altura, ext, rot=rot)
            for logo, ext, rot in zip(logos, extensoes, rotacoes)
        ]
        recortes = _limitar_vizinhos(recortes)
    else:
        recortes = [((0.0, 0.0, float(largura), float(altura)), 0)]

    resultado = []
    for (x0, y0, x1, y1), rot in recortes:
        recorte = img.crop((int(x0), int(y0), int(x1), int(y1)))
        if rot == 90:
            recorte = recorte.transpose(Image.ROTATE_270)  # 90° horário
        elif rot == 180:
            recorte = recorte.transpose(Image.ROTATE_180)
        elif rot == 270:
            recorte = recorte.transpose(Image.ROTATE_90)  # 270° horário
        saida = io.BytesIO()
        recorte.save(saida, format="PNG")
        resultado.append({
            "box_2d": [y0 / altura * 1000, x0 / largura * 1000,
                       y1 / altura * 1000, x1 / largura * 1000],
            "rotacao_graus": rot,
            "imagem_png": saida.getvalue(),
            "largura_px": recorte.size[0],
            "altura_px": recorte.size[1],
        })
    logger.info("recorte: %d recibo(s) detectado(s) (%d logo(s))",
                len(resultado), len(logos))
    return resultado
