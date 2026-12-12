"""Parser dos campos do recibo a partir da transcrição do GLM-OCR local.

O modelo transcreve (impresso + manuscrito, linha por linha); quem
extrai os campos é este parser determinístico, conferido campo a campo
pelo humano na tela. Nada aqui inventa: campo não encontrado volta None
e divergência número x extenso é sinalizada, nunca resolvida sozinha.
"""
import re
import unicodedata

_MESES = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5,
    "junho": 6, "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10,
    "novembro": 11, "dezembro": 12, "november": 11, "october": 10, "december": 12,
    "jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6,
    "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12,
}

_ROMANOS = {"IX": "9", "XIII": "13", "XVII": "17", "XXIII": "23",
            "I": "1", "II": "2", "III": "3", "IV": "4", "V": "5"}

_UNIDADES = {
    "zero": 0, "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3,
    "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9,
    "dez": 10, "onze": 11, "doze": 12, "treze": 13, "quatorze": 14,
    "catorze": 14, "quinze": 15, "dezesseis": 16, "dezessete": 17,
    "dezoito": 18, "dezenove": 19, "vinte": 20, "trinta": 30,
    "quarenta": 40, "cinquenta": 50, "sessenta": 60, "setenta": 70,
    "oitenta": 80, "noventa": 90, "cem": 100, "cento": 100,
    "duzentos": 200, "duzentas": 200, "trezentos": 300, "trezentas": 300,
    "quatrocentos": 400, "quatrocentas": 400, "quinhentos": 500,
    "quinhentas": 500, "seiscentos": 600, "seiscentas": 600,
    "setecentos": 700, "setecentas": 700, "oitocentos": 800,
    "oitocentas": 800, "novecentos": 900, "novecentas": 900,
}


def _sem_acento(texto: str) -> str:
    nfkd = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def valor_por_extenso(texto: str | None) -> float | None:
    """Converte 'quinhentos reais', 'dezessete reais e cinquenta centavos'."""
    if not texto:
        return None
    limpo = _sem_acento(texto).lower()
    limpo = re.sub(r"[^a-z ]", " ", limpo)
    palavras = [p for p in limpo.split() if p not in ("e", "de")]
    if not palavras:
        return None
    total = 0.0
    atual = 0
    centavos = 0
    viu_numero = False
    i = 0
    while i < len(palavras):
        p = palavras[i]
        if p in ("real", "reais"):
            total += atual
            atual = 0
            i += 1
            continue
        if p in ("centavo", "centavos"):
            centavos = atual
            atual = 0
            i += 1
            continue
        if p == "mil":
            atual = (atual or 1) * 1000
            viu_numero = True
            i += 1
            continue
        if p in _UNIDADES:
            atual += _UNIDADES[p]
            viu_numero = True
            i += 1
            continue
        # Palavra desconhecida no meio do extenso: transcrição duvidosa,
        # melhor não converter do que converter errado.
        if viu_numero and p not in ("real", "reais", "centavo", "centavos"):
            return None
        i += 1
    if not viu_numero:
        return None
    return round(total + atual + centavos / 100.0, 2)


def _linhas(texto: str) -> list[str]:
    linhas = []
    for bruta in (texto or "").splitlines():
        linha = bruta.strip().strip("|").strip()
        linha = re.sub(r"\s+", " ", linha)
        if linha and not re.fullmatch(r"[-: ]+", linha):
            linhas.append(linha)
    return linhas


def _numero_recibo(texto: str) -> str | None:
    # Número impresso em vermelho: 5-7 dígitos sozinho. Evita CEP
    # (69.020-140), fone (3234-8804), CNPJ e valores com vírgula.
    candidatos = []
    for m in re.finditer(r"(?<![\d.,/-])(\d{5,7})(?![\d.,/-])", texto):
        num = m.group(1)
        if num.startswith(("69", "92")) and len(num) == 5:
            continue
        candidatos.append(num)
    if not candidatos:
        return None
    # O do recibo costuma vir logo após "RECIBO DE RECEITA".
    pos = _sem_acento(texto).lower().find("recibo de receita")
    if pos >= 0:
        depois = [c for c in candidatos
                  if texto.find(c, pos) >= 0]
        if depois:
            return depois[0]
    return candidatos[0]


def _valor_numerico(texto: str, linhas: list[str]) -> float | None:
    # Quadro "Valor da Contribuição": R$ 150,00 / 75.00 / 500,00.
    padroes = [
        r"R\$\s*([\d.]+,\d{2})",
        r"R\$\s*([\d]+\.\d{2})",
        r"valor da contribu\w*[^0-9]{0,30}([\d.]+,\d{2})",
        r"valor da contribu\w*[^0-9]{0,30}([\d]+\.\d{2})",
    ]
    alvo = texto
    for padrao in padroes:
        m = re.search(padrao, alvo, re.IGNORECASE)
        if m:
            bruto = m.group(1)
            if "," in bruto:
                return float(bruto.replace(".", "").replace(",", "."))
            return float(bruto)
    # Último recurso: primeiro valor com centavos fora do cabeçalho.
    for linha in linhas:
        if re.search(r"cep|fone|cnpj|conta|agencia", _sem_acento(linha).lower()):
            continue
        m = re.search(r"(?<![\d.,-])([\d]{1,3}(?:\.\d{3})*,\d{2})(?![\d-])", linha)
        if m:
            return float(m.group(1).replace(".", "").replace(",", "."))
    return None


def _campo_apos_rotulo(linhas: list[str], rotulos: tuple[str, ...]) -> str | None:
    for i, linha in enumerate(linhas):
        chave = _sem_acento(linha).lower()
        for rotulo in rotulos:
            pos = chave.find(rotulo)
            if pos >= 0:
                resto = linha[pos + len(rotulo):].strip(" :|()_-")
                # Rótulo sozinho na linha: o manuscrito vem na linha seguinte.
                if len(resto) >= 2:
                    return resto
                if i + 1 < len(linhas):
                    prox = linhas[i + 1].strip(" :|()_-")
                    if prox and not re.search(
                            r"importancia|manaus|assinatura|contribuinte",
                            _sem_acento(prox).lower()):
                        return prox
                return resto or None
    return None


def _data(texto: str, ano_padrao: int) -> str | None:
    limpo = _sem_acento(texto).lower()
    m = re.search(
        r"(\d{1,2})\s*(?:de\s*)?(janeiro|fevereiro|marco|abril|maio|junho|julho|"
        r"agosto|setembro|outubro|novembro|dezembro|jan|fev|mar|abr|mai|jun|jul|"
        r"ago|set|out|nov|dez|november|october|december)\b\D{0,12}?(\d{2,4})?", limpo)
    if m:
        dia, mes = int(m.group(1)), _MESES[m.group(2)]
        ano = m.group(3)
        ano = int(ano) if ano else ano_padrao
        if ano < 100:
            ano += 2000
        if 1 <= dia <= 31:
            return f"{ano:04d}-{mes:02d}-{dia:02d}"
    m = re.search(r"\b(\d{1,2})\s+de\s+(\d{1,2})\s+(?:de\s+)?(\d{2,4})\b", limpo)
    if m:
        dia, mes, ano = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if ano < 100:
            ano += 2000
        if 1 <= dia <= 31 and 1 <= mes <= 12:
            return f"{ano:04d}-{mes:02d}-{dia:02d}"
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", limpo)
    if m:
        dia, mes, ano = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if ano < 100:
            ano += 2000
        if 1 <= dia <= 31 and 1 <= mes <= 12:
            return f"{ano:04d}-{mes:02d}-{dia:02d}"
    return None


def _tipo(texto: str) -> str | None:
    limpo = _sem_acento(texto).lower()
    # [X] Dízimo / [x] Oferta, com variações de transcrição.
    if re.search(r"\[\s*[x×]\s*\]\s*dizimo|\(x\)\s*dizimo|x\s+dizimo\b", limpo):
        return "Dízimo"
    if re.search(r"\[\s*[x×]\s*\]\s*oferta|\(x\)\s*oferta|x\s+oferta\b", limpo):
        return "Oferta"
    return None


def _congregacao(linhas: list[str]) -> dict:
    resultado = {}
    bruto = _campo_apos_rotulo(linhas, ("congregacao",))
    if bruto:
        resultado["congregacao_nome"] = bruto
        # O manuscrito quebra em duas linhas: "AMAZONINO" / "mendes 13".
        trecho = bruto
        for i, linha in enumerate(linhas):
            if "congregacao" in _sem_acento(linha).lower():
                trecho = " ".join(linhas[i:i + 3])
                break
        m = re.search(r"\b(XXIII|XVII|XIII|IX)\b", trecho.upper())
        if m:
            resultado["congregacao_numero"] = _ROMANOS[m.group(1)]
        else:
            m = re.search(r"\b(\d{1,2})\b(?!\d)", trecho.split(":", 1)[-1])
            if m and int(m.group(1)) in (9, 13, 17, 23):
                resultado["congregacao_numero"] = str(int(m.group(1)))
    for campo, rotulo in (("casa_oracao_numero", "casa de oracao"),
                          ("area_numero", "area")):
        valor = _campo_apos_rotulo(linhas, (rotulo,))
        m = re.search(r"\d+", valor or "")
        if m:
            resultado[campo] = m.group(0)
            continue
        # Transcricao as vezes poe o manuscrito na linha anterior ao rotulo.
        for i, linha in enumerate(linhas):
            if rotulo in _sem_acento(linha).lower() and i > 0:
                m = re.fullmatch(r"\d{2,4}", linhas[i - 1].strip())
                if m:
                    resultado[campo] = m.group(0)
                break
    return resultado


def parse_transcricao(texto: str, ano_padrao: int) -> dict:
    """Extrai os campos do recibo da transcrição bruta do modelo local."""
    linhas = _linhas(texto)
    nome = _campo_apos_rotulo(linhas, ("contribuinte",))
    extenso = _campo_apos_rotulo(linhas, ("importancia supra de", "importancia supra"))
    if extenso and extenso.count("(") > extenso.count(")"):
        for i, linha in enumerate(linhas):
            if "importancia supra" in _sem_acento(linha).lower() and i + 1 < len(linhas):
                extenso = extenso + " " + linhas[i + 1]
                break
    if extenso:
        extenso = extenso.strip("() ").rstrip("~").strip()
    valor = _valor_numerico(texto, linhas)
    valor_ext = valor_por_extenso(extenso)
    divergencia = bool(
        valor is not None and valor_ext is not None
        and abs(valor - valor_ext) >= 0.01
    )
    resultado = {
        "data": _data(texto, ano_padrao),
        "numero_recibo": _numero_recibo(texto),
        "nome": nome,
        "valor": valor,
        "valor_extenso": extenso or None,
        "divergencia_valor": divergencia,
        "transcricao_bruta": texto,
    }
    tipo = _tipo(texto)
    if tipo:
        resultado["tipo"] = tipo
    resultado.update(_congregacao(linhas))
    return resultado
