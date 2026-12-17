"""Parser PDF (fase 3): texto extraível, detecção de escaneado, e os dois roteamentos
especiais gated — grade de horário lida por VISÃO (pixelrag, um chunk por professor) e
calendário acadêmico estruturado por LLM a partir da extração posicional.
"""

import json
import re
import time
import unicodedata
from typing import NamedTuple

import fitz

from pipelines.config import (FORMAT_ERRORS_PATH, MIN_CHARS, PAGES_PARSED_PATH,
                              PARSED_DIR, PDFS_PARSED_PATH, PII_PATH, SAVE_INTERVAL, SCANNED_PATH)
from pipelines.chunker import campus_do_pdf, e_canoas, secoes_de_campus, sem_outros_campi
from pipelines.dates import extract_date_from_text, get_published_at
from pipelines.listas_nomes import aviso_lista, destino
from pipelines.urls import to_drive_view_url
from rag import llm
from rag.agenda import MESES, periodo


def is_schedule_pdf(title, text=""):
    # deteccao ROBUSTA da grade, em 3 redes (qualquer uma dispara), para NENHUMA grade escapar:
    #  1) titulo "Horarios_..." (o padrao das grades exportadas do aSc); 2) assinatura do exportador
    #  "aSc TimeTables" no conteudo (checagem EXATA, nao substring "asc", que casaria em "basico" etc.);
    #  3) rede estrutural para grade nao-aSc (detalhe logo abaixo). Grade sem "Horarios_" no titulo
    #  (que antes virava texto cru e published_at=None) e pega e passa pela visao (pixelrag).
    t = text or ""
    if "Horários_" in title or "Horarios_" in title or "aSc TimeTables" in t[:1500]:
        return True
    # rede estrutural (grade sem titulo/assinatura aSc): dias da semana por TOKEN, nao por substring
    # (substring casava "Ter" em "Território", "Qui" em "Aqui" e dava falso-positivo, disparando a
    # visao multimodal a toa); o marcador de criacao no formato exato da grade ("criado:"); e >=3
    # faixas de horario HH:MM. Os tres juntos + o teto de paginas evitam a visao num doc mal-detectado.
    head = t[:2500]
    dias = len(re.findall(r"\b(Seg|Ter|Qua|Qui|Sex|Segunda|Terça|Quarta|Quinta|Sexta)\b", head))
    tem_criado = bool(re.search(r"criado\s*:", head, re.IGNORECASE))
    return dias >= 3 and tem_criado and len(re.findall(r"\d{1,2}:\d{2}", head)) >= 3

def is_calendar_pdf(url, text):
    # calendario academico: exige CONTEUDO de calendario (muitas datas), nao so a palavra no URL.
    # uma resolucao que apenas APROVA o calendario (sem as datas em anexo) tem ~0 datas no corpo; se
    # fosse tratada como calendario, o structure_calendar_text (LLM) ALUCINA datas que nao existem no
    # PDF (foi a origem do "03 de agosto"/"Festa Junina 27 de julho" fantasmas nas resolucoes).
    marcador = ("calendario" in url.lower()
                or "CALENDÁRIO ACADÊMICO" in (text or "")[:300].upper()
                or "CALENDARIO ACADEMICO" in (text or "")[:300].upper())
    n_datas = len(re.findall(r"\b\d{1,2}/\d{1,2}/20\d{2}\b|\b\d{1,2}\s+de\s+[a-zç]+\s+de\s+20\d{2}\b",
                             (text or "").lower()))
    # calendario que lista os eventos como "27 - Festa Junina" sob o cabecalho do mes, sem data completa
    n_eventos = len(re.findall(r"(?m)^\s*\d{1,2}(?:\s*(?:a|e|,)\s*\d{1,2})*(?:/\d{1,2})?\s*[-–]\s*\w", text or ""))
    return marcador and (n_datas >= 8 or n_eventos >= 8)

_MESES = ("JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
          "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO")
# cabecalho de mes da grade ("JANEIRO | 2026"): o bloco inteiro e so o mes e o ano; um bloco de
# observacoes que comeca pelo nome do mes ("Janeiro a março: matrículas...") nao e cabecalho
_CABECALHO_MES = re.compile(r"(?i)^(" + "|".join(_MESES) + r")\s*\|?\s*(20\d{2})$")
# marcas invisiveis de direcao de texto e espaco de largura zero que alguns PDFs gravam em volta de cada palavra
_MARCAS_DIRECAO = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮⁦⁧⁨⁩​"))

class LinhaDeTabela(NamedTuple):
    """Uma celula das tabelas do fim do calendario, com o rotulo dela.

    Attributes:
        rotulo: nivel, linha e coluna ("Graduação, Matrícula Online, 1º Semestre"), ou o nome do feriado.
        valor: texto da celula, como o PDF o escreve ("12 a 14/01/2026", "não haverá").
    """
    rotulo: str
    valor: str

# primeira celula que identifica as tabelas do fim: a de cada nivel de ensino e a de feriados
_TABELA_DE_NIVEL = re.compile(r"(?i)n[ií]vel")
_TABELA_DE_FERIADOS = re.compile(r"(?i)feriados\b.*")

def _tabelas_do_fim(page):
    """Acha numa pagina do calendario as tabelas de periodo letivo por nivel e a de feriados.

    Args:
        page: pagina do PyMuPDF.

    Returns:
        Lista de (retangulo da tabela, linhas), cada linha uma LinhaDeTabela. A tabela que nao tem o formato
        esperado (_linhas_da_tabela) fica de fora, e o texto dela segue com o da pagina para o LLM.
    """
    def texto_da(celula):
        return " ".join(page.get_text("text", clip=celula).translate(_MARCAS_DIRECAO).split()) if celula else None

    achadas = []
    for tabela in page.find_tables().tables:
        primeira = texto_da(tabela.rows[0].cells[0]) or ""
        if _TABELA_DE_NIVEL.fullmatch(primeira) or _TABELA_DE_FERIADOS.fullmatch(primeira):
            linhas = _linhas_da_tabela([[texto_da(celula) for celula in linha.cells] for linha in tabela.rows])
            if linhas:
                achadas.append((fitz.Rect(tabela.bbox), linhas))
            else:
                print(f"  [CALENDARIO] tabela fora do formato esperado na pagina {page.number + 1}, segue como texto: {primeira[:60]}")
    return achadas

def _linhas_da_tabela(celulas):
    """Le as celulas de uma tabela do fim do calendario.

    Na de feriados, cada linha e (data, nome), depois do titulo e do cabecalho, que nao tem data. Na de nivel, a
    linha "Nivel" da o nome dele (e abre outra tabela quando aparece no meio), a linha sem rotulo da o nome das
    colunas que valem dali em diante, e o valor mesclado vale para todas, entao sai sem coluna.

    Args:
        celulas: texto de cada celula, por linha; None e a celula coberta pela vizinha mesclada.

    Returns:
        Lista de LinhaDeTabela, uma por celula com valor; None quando a tabela tem data onde so cabe rotulo ou nome
        de coluna, ou a data do feriado fora da primeira de duas colunas.
    """
    if _TABELA_DE_FERIADOS.fullmatch(celulas[0][0]):
        com_data = [linha for linha in celulas if linha[-1] and any(_DATA_BARRA.search(celula or "") for celula in linha)]
        if any(len(linha) != 2 or not _DATA_BARRA.search(linha[0] or "") for linha in com_data):
            return None
        return [LinhaDeTabela(f"{nome} (feriado ou dia não letivo do campus)", data) for data, nome in com_data]
    nivel, colunas, linhas = None, None, []
    for rotulo, *valores in celulas:
        if any(_DATA_BARRA.search(nome or "") for nome in ([rotulo] if rotulo else valores)):
            return None
        if _TABELA_DE_NIVEL.fullmatch(rotulo or ""):
            nivel, colunas = valores[0], None
            continue
        if not rotulo:
            colunas = valores
            continue
        for posicao, valor in enumerate(valores):
            coluna = colunas[posicao] if colunas and None not in valores else None
            if valor:
                linhas.append(LinhaDeTabela(", ".join(parte for parte in (nivel, rotulo, coluna) if parte), valor))
    return linhas

def tabelas_do_calendario(doc):
    """Le as tabelas do fim do calendario, com o rotulo e a data de cada celula juntos.

    Args:
        doc: documento do PyMuPDF.

    Returns:
        Lista de LinhaDeTabela na ordem do documento; vazia quando ele nao tem essas tabelas.
    """
    return [linha for page in doc for _, linhas in _tabelas_do_fim(page) for linha in linhas]

def _fora_das_tabelas(itens, tabelas):
    # palavras ou blocos (x0, y0, x1, y1, ...) com o centro fora de toda tabela do fim
    return [item for item in itens
            if not any(retangulo.contains(fitz.Point((item[0] + item[2]) / 2, (item[1] + item[3]) / 2)) for retangulo, _ in tabelas)]

def _linhas_da_pagina_com_grade(page, tabelas=()):
    """Le uma pagina de calendario com grade de dias pelas coordenadas de cada palavra.

    Alguns PDFs gravam o texto palavra por palavra, e o dia que abre um evento cai noutro bloco
    ("03" num bloco, "a 07- 2ª Etapa" noutro). Remontando cada linha visual pela posicao, o que
    fica a direita da coluna "Sab" da grade e observacao, e a esquerda ficam a grade e o
    cabecalho do mes.

    Args:
        page: pagina do PyMuPDF.
        tabelas: tabelas do fim que a pagina traz (_tabelas_do_fim); o texto delas fica de fora.

    Returns:
        Lista de (cabecalho do mes ou None, texto da observacao) na ordem de leitura, ou None se a
        pagina nao tem grade de dias (tabelas do fim, paginas de resolucao).
    """
    palavras = [(x0, y0, x1, y1, w.translate(_MARCAS_DIRECAO).strip())
                for x0, y0, x1, y1, w, *_ in _fora_das_tabelas(page.get_text("words"), tabelas)]
    palavras = [p for p in palavras if p[4]]
    sabados = [p for p in palavras if p[4].lower() in ("sáb", "sab")]
    if not sabados:
        return None
    borda = max(p[2] for p in sabados) + 3

    # linhas visuais: palavras com o centro vertical a ate 3 pt da linha corrente
    linhas, atual, y_atual = [], [], None
    for p in sorted(palavras, key=lambda p: ((p[1] + p[3]) / 2, p[0])):
        y = (p[1] + p[3]) / 2
        if atual and abs(y - y_atual) > 3:
            linhas.append(atual)
            atual = []
        if not atual:
            y_atual = y
        atual.append(p)
    if atual:
        linhas.append(atual)

    # em cada linha, a esquerda da borda pode ser o cabecalho do mes; a direita e observacao
    saida = []
    for linha in linhas:
        linha.sort(key=lambda p: p[0])
        esquerda = " ".join(p[4] for p in linha if p[0] <= borda)
        direita = " ".join(p[4] for p in linha if p[0] > borda)
        cabecalho = _CABECALHO_MES.match(" ".join(esquerda.split()))
        saida.append((f"{cabecalho.group(1).upper()} {cabecalho.group(2)}" if cabecalho else None, direita))
    return saida

def extract_calendar_text(doc):
    # le cada pagina por posicao e prefixa CADA linha de observacao com o mes/ano da secao corrente,
    # corrigindo a ordem embaralhada do PDF; descarta a grade de dias. pagina com grade e lida pelas
    # palavras (_linhas_da_pagina_com_grade); a sem grade, pelos blocos de texto. as tabelas do fim ficam de fora:
    # sao lidas celula a celula (tabelas_do_calendario)
    dias_semana = {"dom", "seg", "ter", "qua", "qui", "sex", "sáb", "sab"}
    saida = []
    secao_atual = None
    for page in doc:
        tabelas = _tabelas_do_fim(page)
        por_palavra = _linhas_da_pagina_com_grade(page, tabelas)
        if por_palavra is not None:
            for cabecalho, texto in por_palavra:
                if cabecalho:
                    secao_atual = cabecalho
                if texto:
                    saida.append(f"({secao_atual}) {texto}" if secao_atual else texto)
            continue
        blocks = sorted(_fora_das_tabelas(page.get_text("blocks"), tabelas), key=lambda b: (round(b[1]), round(b[0])))
        for b in blocks:
            bloco = b[4].translate(_MARCAS_DIRECAO).strip()
            if not bloco:
                continue
            cabecalho = _CABECALHO_MES.match(" ".join(bloco.split()))
            if cabecalho:
                secao_atual = f"{cabecalho.group(1).upper()} {cabecalho.group(2)}"  # ex: "JUNHO 2026"
                continue
            for linha in bloco.splitlines():
                linha = linha.strip()
                # ignora ruido da grade: vazio, so numeros, ou dia da semana
                if not linha or linha.replace(" ", "").isdigit() or linha.lower() in dias_semana:
                    continue
                saida.append(f"({secao_atual}) {linha}" if secao_atual else linha)
    return "\n".join(saida)

_NUM_MES = {m.lower(): i + 1 for i, m in enumerate(_MESES)}
_DIAS_DO_EVENTO = re.compile(r"^(\d{1,2}(?:\s*(?:a|e|,)\s*\d{1,2})*)\s*[-–:]")
# o numero que abre a faixa nao pode ser o mes de uma data: "23/03 a 05/04" nao e "03 a 05/04"
_FAIXA_BARRA = re.compile(r"(?<![\d/])(\d{1,2})\s*a\s*(\d{1,2})/(\d{1,2})\b")
# dia que o PDF grava em dois pedacos no comeco do evento: "1 9 a 21 - Semana..."
_DIA_PARTIDO = re.compile(r"^(\d) (\d)(?=\s*(?:a|e|,)\s*\d|\s*[-–:])")
_DATA_BARRA = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b")
_DIAS_DE_MES = re.compile(r"\b(\d{1,2}(?:\s*(?:a|e|,)\s*\d{1,2})*)\s+de\s+(" + "|".join(_NUM_MES) + r")\b")
# data com o ano junto do mes ("08 de setembro de 2028", "outubro de 2026"); "Lei 14.986/2024" nao e data
_DATA_DE_MES_E_ANO = re.compile(r"(?:\b(\d{1,2}(?:\s*(?:a|e|,)\s*\d{1,2})*)\s+de\s+)?\b("
                                + "|".join(_NUM_MES) + r")\s+de\s+(20\d{2})\b")
_DATA_COM_ANO = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_SECAO_COM_ANO = re.compile(r"\((\w+)\s+(20\d{2})\)\s*(.*)$")
# primeira linha da saida do estruturador
_ANO_DO_CALENDARIO = re.compile(r"(?i)\s*ano do calend[aá]rio:\s*(20\d{2})")

def _valida(dia, mes):
    return {(int(dia), int(mes))} if 1 <= int(dia) <= 31 and 1 <= int(mes) <= 12 else set()

def _datas_do_cru(cru, ano=None):
    # (dia, mes) de cada data do texto posicional: eventos "(MES AAAA) 05 a 07 - X" levam o mes da
    # secao; faixas "05 a 07/01" e datas "17/02/2026" das tabelas levam o mes escrito, e a faixa que
    # vira o mes ("27 a 10/02") comeca no mes da secao. data com ano anterior ao do calendario (a
    # assinatura da resolucao, linha herdada do calendario anterior) nao e evento dele
    datas = set()
    for linha in cru.split("\n"):
        secao = re.match(r"\((\w+)[^)]*\)\s*(.*)$", linha)
        mes_secao = _NUM_MES.get(secao.group(1).lower()) if secao else None
        corpo = secao.group(2) if secao else linha
        for d1, d2, mes in _FAIXA_BARRA.findall(corpo):
            vira_o_mes = int(d1) > int(d2) and mes_secao
            datas |= _valida(d1, mes_secao if vira_o_mes else mes) | _valida(d2, mes)
        for dia, mes, ano_data in _DATA_BARRA.findall(corpo):
            if not (ano and ano_data and int(ano_data) < ano):
                datas |= _valida(dia, mes)
        evento = _DIAS_DO_EVENTO.match(_DIA_PARTIDO.sub(r"\1\2", corpo))
        if evento and mes_secao:
            for dia in re.findall(r"\d{1,2}", evento.group(1)):
                datas |= _valida(dia, mes_secao)
    return datas

def _datas_estruturadas(texto, ano=None):
    # (dia, mes) de cada data da saida do estruturador ("05 a 07 de janeiro", "03 e 04 de fevereiro");
    # linha so com ano anterior ao do calendario fica de fora, como no texto do PDF
    datas = set()
    for linha in texto.lower().split("\n"):
        anos = {int(a) for a in re.findall(r"\b(20\d{2})\b", linha)}
        if ano and anos and max(anos) < ano:
            continue
        for dias, mes in _DIAS_DE_MES.findall(linha):
            for dia in re.findall(r"\d{1,2}", dias):
                datas |= _valida(dia, _NUM_MES[mes])
        for dia, mes, _ in _DATA_BARRA.findall(linha):
            datas |= _valida(dia, mes)
    return datas

def _datas_com_ano(texto):
    # (dia, mes, ano) de cada data da saida com o ano escrito; dia None quando a data e so mes e ano
    datas = set()
    for linha in texto.lower().split("\n"):
        for dias, mes, ano in _DATA_DE_MES_E_ANO.findall(linha):
            if not dias:
                datas.add((None, _NUM_MES[mes], int(ano)))
            for dia in re.findall(r"\d{1,2}", dias):
                if _valida(dia, _NUM_MES[mes]):
                    datas.add((int(dia), _NUM_MES[mes], int(ano)))
        for dia, mes, ano in _DATA_COM_ANO.findall(linha):
            if _valida(dia, mes):
                datas.add((int(dia), int(mes), int(ano)))
    return datas

def _anos_do_cru(cru):
    # {(dia, mes): anos} do texto posicional, pelo ano da secao do evento ou pelo ano escrito na data
    anos = {}
    for linha in cru.split("\n"):
        secao = _SECAO_COM_ANO.match(linha)
        corpo = secao.group(3) if secao else linha
        for dia, mes, ano in _DATA_COM_ANO.findall(corpo):
            for data in _valida(dia, mes):
                anos.setdefault(data, set()).add(int(ano))
        evento = _DIAS_DO_EVENTO.match(_DIA_PARTIDO.sub(r"\1\2", corpo))
        mes_secao = _NUM_MES.get(secao.group(1).lower()) if secao else None
        if evento and mes_secao:
            for dia in re.findall(r"\d{1,2}", evento.group(1)):
                for data in _valida(dia, mes_secao):
                    anos.setdefault(data, set()).add(int(secao.group(2)))
    return anos

class ConferenciaCalendario(NamedTuple):
    """Divergencias do calendario estruturado em relacao ao texto do PDF.

    Attributes:
        omitidas: (dia, mes) do PDF ausentes da saida.
        inventadas: (dia, mes) da saida que o PDF nao traz.
        ano_fora: (dia ou None, mes, ano) da saida com ano diferente do ano do calendario e do seguinte.
        ano_divergente: (dia, mes, ano) da saida, dentro dos dois anos, cujo dia e mes o PDF traz so com
            outro ano.
        ano_no_pdf: {(dia, mes, ano) de ano errado: anos do calendario e do seguinte com que o PDF traz o
            mesmo dia e mes}, a correcao que a releitura recebe; vazio quando o PDF nao traz nenhum.
    """
    omitidas: list
    inventadas: list
    ano_fora: list
    ano_divergente: list
    ano_no_pdf: dict

# campos da conferencia que contam como divergencia (o calendar_check guarda a contagem de cada um)
CAMPOS_DE_DIVERGENCIA = ("omitidas", "inventadas", "ano_fora", "ano_divergente")

def calendario_divergente(conferencia):
    """Diz se a conferencia de um calendario (o calendar_check do parse_pdf) achou alguma divergencia.

    Args:
        conferencia: dict com a contagem de cada campo de CAMPOS_DE_DIVERGENCIA, ou None.

    Returns:
        True se algum campo tem contagem maior que zero.
    """
    return any((conferencia or {}).get(campo) for campo in CAMPOS_DE_DIVERGENCIA)

def confere_calendario(cru, estruturado):
    """Confere as datas do calendario estruturado contra o texto extraido do PDF.

    Args:
        cru: saida do extract_calendar_text.
        estruturado: saida do LLM, um evento por linha, apos "Ano do calendario: AAAA".

    Returns:
        ConferenciaCalendario com as datas omitidas e inventadas (dia e mes), as datas com ano errado (fora
        do ano do calendario e do seguinte, ou, dentro deles, diferente de todos os anos com que o PDF traz
        o mesmo dia e mes) e, para cada data de ano errado, os anos do calendario com que o PDF a traz.
    """
    cabecalho = _ANO_DO_CALENDARIO.match(estruturado or "")
    ano = int(cabecalho.group(1)) if cabecalho else None
    no_pdf, na_saida = _datas_do_cru(cru, ano), _datas_estruturadas(estruturado, ano)
    ordem = lambda data: (data[1], data[0])

    # ano da data contra a janela do calendario e contra o ano que o PDF da ao mesmo dia e mes
    com_ano = _datas_com_ano(estruturado or "") if ano else set()
    anos_no_pdf = _anos_do_cru(cru)
    na_janela = lambda data: data[2] in (ano, ano + 1)
    ano_fora = [data for data in com_ano if not na_janela(data)]
    ano_divergente = [data for data in com_ano if na_janela(data) and data[0] and data[:2] in anos_no_pdf
                      and data[2] not in anos_no_pdf[data[:2]]]
    ano_no_pdf = {data: sorted(outro for outro in anos_no_pdf.get(data[:2], ()) if outro in (ano, ano + 1))
                  for data in ano_fora + ano_divergente if data[0]}
    ordem_com_ano = lambda data: (data[2], data[1], data[0] or 0)
    return ConferenciaCalendario(sorted(no_pdf - na_saida, key=ordem), sorted(na_saida - no_pdf, key=ordem),
                                 sorted(ano_fora, key=ordem_com_ano), sorted(ano_divergente, key=ordem_com_ano),
                                 ano_no_pdf)

def _revisao_do_calendario(conferencia):
    # devolve ao modelo, na leitura seguinte, as datas que a conferencia apontou
    lista = lambda datas: ", ".join(f"{dia:02d}/{mes:02d}" for dia, mes in datas)
    com_ano = lambda dia, mes, ano: f"{dia:02d}/{mes:02d}/{ano}" if dia else f"{mes:02d}/{ano}"
    partes = []
    if conferencia.omitidas:
        partes.append(f"estas datas estao no documento e faltaram na leitura anterior; inclua o evento de cada uma: {lista(conferencia.omitidas)}")
    if conferencia.inventadas:
        partes.append(f"estas datas da leitura anterior NAO estao no documento; corrija pelo documento ou remova a linha: {lista(conferencia.inventadas)}")

    # data de ano errado: o ano que o PDF da ao mesmo dia e mes, ou a linha sai quando ele nao da nenhum
    ano_errado = conferencia.ano_fora + conferencia.ano_divergente
    trocar = [(data, conferencia.ano_no_pdf[data][0]) for data in ano_errado if len(conferencia.ano_no_pdf.get(data, ())) == 1]
    remover = [data for data in ano_errado if data[0] and not conferencia.ano_no_pdf.get(data)]
    conferir = [data for data in ano_errado if data not in dict(trocar) and data not in remover]
    if trocar:
        partes.append("estas datas da leitura anterior estao com o ano errado, e o documento traz o mesmo dia e mes no ano "
                      "indicado depois da seta; escreva a data com esse ano: "
                      + ", ".join(f"{com_ano(*data)} -> {com_ano(data[0], data[1], certo)}" for data, certo in trocar))
    if remover:
        partes.append("estas datas da leitura anterior tem ano fora do calendario ou diferente do documento, e o documento "
                      "nao traz o mesmo dia e mes no ano do calendario nem no seguinte; remova a linha de cada uma, sem "
                      f"trocar a data por 'data a definir': {', '.join(com_ano(*data) for data in remover)}")
    if conferir:
        partes.append("estas datas da leitura anterior tem o ano fora do calendario ou diferente do documento; corrija o ano "
                      f"pelo documento ou remova a linha: {', '.join(com_ano(*data) for data in conferir)}")
    return "\n\n                Revisao da leitura anterior: " + "; ".join(partes) + "." if partes else ""

def texto_com_tabelas(text, tabelas):
    """Texto do calendario com as linhas das tabelas do fim, como o PDF as escreve, contra o qual a saida e conferida.

    Args:
        text: saida do extract_calendar_text.
        tabelas: saida do tabelas_do_calendario.

    Returns:
        O texto seguido de uma linha "rotulo: valor" por celula.
    """
    return "\n".join([text, *(f"{linha.rotulo}: {linha.valor}" for linha in tabelas)])

def _com_ano_certo(valor, anos_no_pdf, ano):
    # valor da celula com o ano fora do calendario corrigido, ou None quando a linha deve sair. celula em que toda
    # data e de outro ano foi herdada de outro calendario; numa faixa com so uma ponta fora, vale o ano que o PDF da ao
    # mesmo dia e mes, quando e um so
    datas = _DATA_COM_ANO.findall(valor)
    fora = [data for data in datas if int(data[2]) not in (ano, ano + 1)]
    if not fora:
        return valor
    if len(fora) == len(datas):
        return None
    for dia, mes, ano_errado in fora:
        certos = [certo for certo in anos_no_pdf.get((int(dia), int(mes)), ()) if certo in (ano, ano + 1)]
        if len(certos) != 1:
            return None
        valor = valor.replace(f"{dia}/{mes}/{ano_errado}", f"{dia}/{mes}/{certos[0]}")
    return valor

def _valor_por_extenso(valor):
    # "12 a 14/01/2026" vira "12 a 14 de janeiro de 2026"; o que nao e so uma data ou um periodo fica como esta
    lido = periodo(valor)
    if not lido:
        return valor
    inicio, fim = lido
    ate = f"{fim.day:02d} de {MESES[fim.month - 1]} de {fim.year}"
    if inicio == fim:
        return ate
    mes_do_inicio = f" de {MESES[inicio.month - 1]}" if (inicio.month, inicio.year) != (fim.month, fim.year) else ""
    ano_do_inicio = f" de {inicio.year}" if inicio.year != fim.year else ""
    return f"{inicio.day:02d}{mes_do_inicio}{ano_do_inicio} a {ate}"

def linhas_das_tabelas(text, tabelas, ano):
    """Escreve as tabelas do fim do calendario como linhas de evento, sem passar pelo LLM.

    Args:
        text: saida do extract_calendar_text.
        tabelas: saida do tabelas_do_calendario.
        ano: ano do calendario.

    Returns:
        Lista de frases "Graduação, Matrícula Online, 1º Semestre: 12 a 14 de janeiro de 2026.", sem as linhas
        herdadas de outro calendario e com o ano errado de uma ponta corrigido pelo proprio PDF.
    """
    anos_no_pdf, frases = _anos_do_cru(texto_com_tabelas(text, tabelas)), []
    for rotulo, valor in tabelas:
        certo = _com_ano_certo(valor, anos_no_pdf, ano)
        if certo != valor:
            print(f"  [CALENDARIO] ano errado na tabela do PDF: {rotulo}: {valor} -> {certo or 'linha removida'}")
        if certo:
            frases.append(f"{rotulo}: {_valor_por_extenso(certo).rstrip('.')}.")
    return frases

def structure_calendar_text(text, tabelas=()):
    """Estrutura o calendario em um evento por linha, conferindo as datas contra o texto do PDF.

    O LLM le as observacoes de cada mes; as tabelas do fim entram escritas pelo codigo (linhas_das_tabelas), porque
    a conferencia ve datas e nao rotulos, e um rotulo trocado pelo LLM passaria.

    Args:
        text: saida do extract_calendar_text.
        tabelas: saida do tabelas_do_calendario.

    Returns:
        Par (texto, conferencia): a melhor de ate 3 leituras (a primeira sem divergencia nenhuma, ou a
        com menos datas de ano errado e, entre essas, com menos datas omitidas e inventadas), seguida das
        linhas das tabelas, e o dict com a contagem de cada campo de CAMPOS_DE_DIVERGENCIA do texto inteiro
        e as "leituras" feitas. Sem leitura valida, devolve o texto cru e conferencia None.
    """
    prompt = f"""Este e o texto de um calendario academico do IFRS Campus Canoas, extraido de PDF (grades de dias misturadas com observacoes por mes).
                Extraia CADA evento datado em uma frase simples, uma por linha, sem texto adicional.
                Cada linha do calendario no formato "DIA - Nome do evento" (ou "DIA a DIA - Nome") pertence ao mes da secao em que aparece. Componha a data completa com dia, mes e ano.
                A PRIMEIRA linha da saida e obrigatoriamente "Ano do calendario: AAAA".
                Percorra o documento inteiro: inclua todos os meses, inclusive os do ano seguinte que o calendario trouxer (ex: janeiro e fevereiro do proximo ano). Nao pare em dezembro.
                Se o texto trouxer as tabelas do fim do documento, inclua-as, uma linha por celula datada: periodo letivo de cada nivel e de cada semestre ou trimestre, matricula online, processamento, homologacao e ajustes de matricula, e a lista de feriados. Nomeie o nivel e o semestre em cada linha.
                Use so as datas escritas no documento; evento com dia a definir ("xx") fica com "data a definir" e o mes.

                Formato de saida, um por linha:
                Ano do calendario: AAAA
                Nome do evento: DD de mes de AAAA.
                Nome do evento: DD a DD de mes de AAAA.

                Nao inclua a grade de dias, so os eventos. Nao escreva nada alem das frases.

                {text}"""
    melhor, leituras, pontuacao_melhor, revisao = None, 0, None, ""
    for attempt in range(3):
        try:
            content = (llm.completar(prompt + revisao, temperatura=0.3, leve=True) or "").strip()
        except Exception as e:
            wait = 30 * (attempt + 1)
            print(f"  ERRO estruturação calendário (tentativa {attempt+1}/3): {e}")
            time.sleep(wait)
            continue
        if not _ANO_DO_CALENDARIO.match(content):
            continue

        # fica com a leitura de menos datas de ano errado e depois de menos divergencias; para na limpa
        conferida = confere_calendario(text, content)
        pontuacao = (len(conferida.ano_fora) + len(conferida.ano_divergente),
                     len(conferida.omitidas) + len(conferida.inventadas))
        if pontuacao_melhor is None or pontuacao < pontuacao_melhor:
            melhor, pontuacao_melhor = content, pontuacao
        leituras = attempt + 1
        if pontuacao == (0, 0):
            break
        revisao = _revisao_do_calendario(conferida)
    cru = texto_com_tabelas(text, tabelas)
    if melhor is None:
        return cru, None

    # texto inteiro, com as tabelas escritas pelo codigo, conferido de novo contra o PDF
    ano = int(_ANO_DO_CALENDARIO.match(melhor).group(1))
    melhor = "\n".join([melhor, *linhas_das_tabelas(text, tabelas, ano)])
    conferida = confere_calendario(cru, melhor)
    return melhor, {**{campo: len(getattr(conferida, campo)) for campo in CAMPOS_DE_DIVERGENCIA}, "leituras": leituras}

def structure_schedule_text(text):
    prompt = f"""Extraia as informações de professor e disciplina deste horário em frases simples. Adicione o ano primeiro
                Siga EXATAMENTE este formato, uma frase por linha, sem texto adicional:

                Ano documento: 2026
                Professor X leciona Disciplina Y na Sala Z no Curso W semestre N.

                Exemplo:
                Ano documento: 2026
                Rafael Pinto leciona Estrutura de Dados no LAB E10 (INF) no TADS 3º semestre.
                Márcio Bigolin leciona Desenvolvimento Web II no LAB D10 (INF) no TADS 5º semestre.

                Não escreva nada além das frases no formato acima.

                {text}"""
    for attempt in range(3):
        try:
            content = llm.completar(prompt, temperatura=0.6, leve=True)
            if not content:
                return text
            return content.strip()
        except Exception as e:
            wait = 30 * (attempt + 1)
            print(f"  ERRO estruturação (tentativa {attempt+1}/3): {e}")
            print(f"  Aguardando {wait}s...")
            time.sleep(wait)
    return text

_SCHED_VISION_PROMPT = (
    "Esta imagem é a grade de horário semanal de uma turma do IFRS Campus Canoas (formato aSc "
    "TimeTables: colunas = dias Seg a Sex; linhas = faixas de horário; cada célula preenchida traz a "
    "DISCIPLINA, o PROFESSOR e a SALA). Leia o cabeçalho da imagem para o curso/turma/turno e o ano/semestre.\n\n"
    "Extraia TODAS as aulas e agrupe POR PROFESSOR. Uma linha por professor, no formato EXATO:\n"
    "Disciplinas do professor NOME (curso/turma T, ANO/SEM): DISCIPLINA (DIA HH:MM-HH:MM, sala SALA); OUTRA (...).\n"
    "Regras: DIA por extenso (Segunda a Sexta), tirado do cabeçalho Seg/Ter/Qua/Qui/Sex da COLUNA onde a célula está "
    "(confira a coluna de cada célula antes de escrever o dia); use o horário e a sala da célula; nomes de professor são "
    "pessoas; se uma aula não tiver professor identificável, omita-a. Não escreva nada além das linhas."
)

def _norm_conteudo(s):
    return re.sub(r"\s+", "", (s or "").lower())

_DIAS_ABREV = {"seg": "segunda", "ter": "terca", "qua": "quarta", "qui": "quinta", "sex": "sexta", "sab": "sabado"}
_AULA_RX = re.compile(r"([^;:()]+?)\s*\((segunda|ter[cç]a|quarta|quinta|sexta|s[aá]bado)\b", re.IGNORECASE)

def _sem_acento(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()

def _dias_conferem(saida, pg):
    # GATE de dia por POSICAO: o gate de horario/sala confere so tokens contra o raw e deixa passar
    # dia trocado. Aqui cada aula emitida (disciplina + dia) e conferida contra a coluna onde a
    # disciplina aparece na pagina, medida pelas coordenadas das palavras e pelo cabecalho Seg..Sex.
    # Sem cabecalho de dias reconhecivel ou sem a disciplina na pagina, nao ha como conferir: passa.
    cabecalho = {}
    palavras = pg.get_text("words")
    for x0, y0, x1, y1, w, *_ in palavras:
        dia = _DIAS_ABREV.get(_sem_acento(w).strip(".:")[:3]) if len(w.strip(".:")) in (3, 5, 6, 7) else None
        if dia and (dia not in cabecalho or y0 < cabecalho[dia][1]):
            cabecalho[dia] = ((x0 + x1) / 2, y0)
    if len(cabecalho) < 3:
        return True
    centros = {dia: x for dia, (x, _) in cabecalho.items()}
    topo = max(y for _, y in cabecalho.values())

    # dias em que cada palavra aparece abaixo do cabecalho (coluna = cabecalho mais proximo em x)
    dias_da_palavra = {}
    for x0, y0, x1, y1, w, *_ in palavras:
        if y0 <= topo:
            continue
        chave = _sem_acento(w).strip(".,:;")
        dia = min(centros, key=lambda d: abs(centros[d] - (x0 + x1) / 2))
        dias_da_palavra.setdefault(chave, set()).add(dia)

    # cada aula e conferida pela palavra mais longa do nome que esta na pagina e que nao aparece em
    # outra disciplina da mesma saida ("Fís" de "Fís I" e de "Ed Fís I" e ambigua e nao serve)
    aulas = [(disciplina.strip(), dia) for disciplina, dia in _AULA_RX.findall(saida)]
    tokens_de = {d: {_sem_acento(t).strip(".,:;") for t in d.split()} for d, _ in aulas}
    for disciplina, dia in aulas:
        outras = set().union(*(tk for d, tk in tokens_de.items() if d != disciplina))
        candidatos = [t for t in tokens_de[disciplina] if len(t) >= 3 and t in dias_da_palavra and t not in outras]
        if not candidatos:
            continue
        token = max(candidatos, key=len)
        if _sem_acento(dia)[:5] not in {d[:5] for d in dias_da_palavra[token]}:
            return False
    return True

_DIA_EXTENSO = {"segunda": "Segunda", "terca": "Terça", "quarta": "Quarta", "quinta": "Quinta",
                "sexta": "Sexta", "sabado": "Sábado"}
_FAIXA_RX = re.compile(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$")

def _textos_fora_das_celulas(spans, grupos, esquerda, topo, dias, faixas):
    """Lista os textos da area da grade que nenhuma celula lida cobriu.

    A area vai da coluna de rotulos de horario ate meia coluna depois de "Sex", e do cabecalho ate
    meia faixa depois do ultimo rotulo: sai do cabecalho e dos rotulos, nao das celulas, para nao
    encolher quando o desenho das celulas some. Ficam de fora a linha sem aula (rotulo da esquerda
    que nao e faixa de horario, como "Intervalo Manhã/Tarde") e a assinatura do gerador.

    Args:
        spans: (texto, tamanho, Rect) de todos os textos da pagina.
        grupos: celulas lidas, cada uma com os spans que entraram nela.
        esquerda: borda direita da coluna de rotulos de horario.
        topo: borda de baixo do cabecalho Seg..Sex.
        dias: Rect de cada dia do cabecalho.
        faixas: ((inicio, fim), y do rotulo) de cada faixa de horario.

    Returns:
        Lista de textos orfaos; vazia quando toda a grade foi lida.
    """
    centros = sorted((r.x0 + r.x1) / 2 for r in dias.values())
    coluna = (centros[-1] - centros[0]) / (len(centros) - 1)
    alturas = sorted(y for _, y in faixas)
    passo = (alturas[-1] - alturas[0]) / (len(alturas) - 1)
    direita, fundo = centros[-1] + coluna / 2, alturas[-1] + passo / 2
    linhas_sem_aula = [(r.y0 + r.y1) / 2 for t, _, r in spans
                       if r.x0 < esquerda and (r.y0 + r.y1) / 2 > topo and not t.isdigit() and not _FAIXA_RX.match(t)]
    usados = {(t, round(r.x0), round(r.y0)) for g in grupos for t, _, r in g["spans"].values()}

    # texto que atravessa a borda da propria celula: o desenho esta desalinhado do texto
    orfaos = [t for g in grupos for t, _, r in g["spans"].values()
              if r.x0 < g["rect"].x0 - 2 or r.x1 > g["rect"].x1 + 2 or r.y0 < g["rect"].y0 - 2 or r.y1 > g["rect"].y1 + 2]
    for texto, _, r in spans:
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        if not (esquerda < cx < direita and topo < cy < fundo) or texto == "aSc TimeTables":
            continue
        if (texto, round(r.x0), round(r.y0)) in usados or any(abs(cy - y) < passo / 2 for y in linhas_sem_aula):
            continue
        orfaos.append(texto)
    return orfaos

def ler_grade_asc(pg):
    # le uma pagina de grade aSc TimeTables pelas COORDENADAS, sem visao: cada celula e um retangulo
    # colorido; o dia e a coluna do cabecalho Seg..Sex mais proxima do centro da celula; o horario
    # vem das faixas da coluna da esquerda cujo rotulo cai dentro da celula; dentro da celula, a fonte
    # maior e a disciplina, a menor e o professor e a do meio e a sala. Devolve as linhas no formato
    # da visao (uma por professor) ou None quando a pagina nao tem a estrutura reconhecivel
    spans = [(s["text"].strip(), s["size"], fitz.Rect(s["bbox"]))
             for b in pg.get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"] if s["text"].strip()]
    dias = {}
    for texto, _, r in spans:
        dia = _DIAS_ABREV.get(_sem_acento(texto)[:3]) if len(texto) == 3 else None
        if dia and (dia not in dias or r.y0 < dias[dia].y0):
            dias[dia] = r
    if len(dias) < 5:
        return None
    topo = max(r.y1 for r in dias.values())
    esquerda = min(r.x0 for r in dias.values())
    rotulos = [(t, r) for t, _, r in spans if _FAIXA_RX.match(t) and r.x1 < esquerda]
    if len(rotulos) < 3:
        return None
    faixas = [(_FAIXA_RX.match(t).groups(), (r.y0 + r.y1) / 2) for t, r in rotulos]
    # a grade comeca logo apos a coluna dos rotulos de horario (as celulas de segunda vao alem do "Seg")
    esquerda = max(r.x1 for _, r in rotulos)

    # celulas: retangulos preenchidos (nao brancos) dentro da grade, sem repetir o mesmo retangulo
    celulas, vistos = [], set()
    for d in pg.get_drawings():
        r, cor = d.get("rect"), d.get("fill")
        if not r or not cor or r.width < 15 or r.height < 10 or min(cor) > 0.95:
            continue
        chave = tuple(round(v) for v in (r.x0, r.y0, r.x1, r.y1))
        if r.y0 < topo or r.x0 < esquerda - 5 or chave in vistos:
            continue
        vistos.add(chave)
        celulas.append(r)

    # titulo da turma (maior fonte fora do cabecalho) e semestre ("2026/2")
    turma = max((s for s in spans if s[2].y1 <= topo and s[0] not in ("Seg", "Ter", "Qua", "Qui", "Sex")),
                key=lambda s: s[1], default=("", 0, None))[0]
    semestre = next((t for t, _, _ in spans if re.fullmatch(r"20\d\d/[12]", t)), "")

    # aula com varios professores e pintada em listras diagonais, cada listra um poligono cujo contorno
    # cobre so parte da celula: retangulos que se sobrepoem com AREA positiva sao a mesma celula (uniao).
    # celulas vizinhas so encostam na borda (inclusive as metades lado a lado de uma celula dividida)
    def sobrepoe(a, b):
        return min(a.x1, b.x1) - max(a.x0, b.x0) > 2 and min(a.y1, b.y1) - max(a.y0, b.y0) > 2
    uniao = []
    for cel in celulas:
        juntos = [u for u in uniao if sobrepoe(u, cel)]
        for u in juntos:
            uniao.remove(u)
            cel = cel | u
        uniao.append(fitz.Rect(cel))
    centro_dia = {d: (r.x0 + r.x1) / 2 for d, r in dias.items()}
    grupos = []
    for cel in uniao:
        dentro = [s for s in spans if cel.contains(fitz.Point((s[2].x0 + s[2].x1) / 2, (s[2].y0 + s[2].y1) / 2))]
        cobertas = tuple(f for f, y in faixas if cel.y0 <= y <= cel.y1)
        if dentro and cobertas:
            dia = min(centro_dia, key=lambda d: abs(centro_dia[d] - (cel.x0 + cel.x1) / 2))
            grupos.append({"rect": cel, "dia": dia, "faixas": cobertas,
                           "spans": {(t, round(sz, 1), round(r.x0), round(r.y0)): (t, sz, r) for t, sz, r in dentro}})

    # texto da area da grade que nao caiu em celula lida: o desenho do PDF mudou (celula sem
    # preenchimento, coluna deslocada) e a leitura sairia parcial ou vazia em silencio
    if _textos_fora_das_celulas(spans, grupos, esquerda, topo, dias, faixas):
        return None

    # dentro da celula: fonte maior = disciplina, menor = professor(es), a do meio = sala
    y_da_faixa = dict(faixas)
    aulas = []
    for g in grupos:
        dentro = sorted(g["spans"].values(), key=lambda s: (round(s[2].y0), s[2].x0))
        tamanhos = sorted({round(s[1], 1) for s in dentro})
        juntar = lambda tam: " ".join(t for t, sz, _ in dentro if round(sz, 1) == tam).strip()
        disciplina = juntar(tamanhos[-1])
        professor = juntar(tamanhos[0]) if len(tamanhos) >= 2 else ""
        sala = juntar(tamanhos[1]) if len(tamanhos) >= 3 else ""
        # com so dois tamanhos, o texto menor e professor se estiver na metade de cima da celula (canto
        # superior direito no aSc); na metade de baixo e a sala de uma aula sem professor
        if len(tamanhos) == 2:
            menores = [r for t, sz, r in dentro if round(sz, 1) == tamanhos[0]]
            meio = (g["rect"].y0 + g["rect"].y1) / 2
            if all((r.y0 + r.y1) / 2 > meio for r in menores):
                professor, sala = "", juntar(tamanhos[0])
        cobertas = sorted(g["faixas"], key=lambda f: y_da_faixa[f])
        inicio, fim = cobertas[0][0], cobertas[-1][1]
        for nome in [p.strip() for p in professor.split("/") if p.strip()] or [""]:
            aulas.append((nome, disciplina, _DIA_EXTENSO[g["dia"]], inicio, fim, sala))
    rotulo = ", ".join(x for x in (turma, semestre) if x)
    if not aulas:
        return [f"Grade de horários da turma {rotulo}: nenhuma aula cadastrada no arquivo publicado."]

    # agrupa por professor, na ordem da semana, no formato da visao
    ordem_dia = list(_DIA_EXTENSO.values())
    por_professor = {}
    for nome, disc, dia, ini, fim, sala in sorted(aulas, key=lambda a: (ordem_dia.index(a[2]), a[3])):
        por_professor.setdefault(nome, []).append(f"{disc} ({dia} {ini}-{fim}" + (f", sala {sala})" if sala else ")"))
    linhas = []
    for nome, itens in por_professor.items():
        cabeca = f"Disciplinas do professor {nome}" if nome else "Aulas sem professor identificado"
        linhas.append(f"{cabeca} ({rotulo}): " + "; ".join(itens) + ".")
    return linhas

def _grade_ano_raw(raw_text, title):
    # ano do RAW, DETERMINISTICO (mais confiavel que regex sobre a saida da visao, que pode alucinar):
    # "Horario criado:DD/MM/AAAA" no cabecalho, ou o ano no titulo "Horarios_AAAA_S".
    m = re.search(r"criado:\s*\d{2}/\d{2}/(20[0-3]\d)", raw_text or "")
    if m:
        return m.group(1)
    m = re.search(r"(20[0-3]\d)", title or "")
    return m.group(1) if m else None

def structure_schedule_vision(doc, max_pages=30):
    # cada pagina e lida primeiro pelas COORDENADAS (ler_grade_asc, deterministico, sem LLM); so a
    # pagina cuja estrutura aSc nao e reconhecida vai para a visao abaixo.
    # PIXELRAG: renderiza cada pagina da grade e extrai por VISAO (modelo multimodal), agregando por
    # professor. O layout 2D da grade aSc derrota a extracao de texto (a celula transborda a linha e a
    # coluna funde); a visao le o grid como um humano. GATE anti-alucinacao: horarios/salas emitidos
    # tem que existir no raw da pagina, senao a pagina e DESCARTADA (nao entra fato inventado na base).
    # max_pages=30: as grades reais observadas tem <=10 paginas (margem 3x); e o teto so protege contra
    # um PDF patologico mal-detectado. Se um dia uma grade legitima exceder, o excedente NAO some em
    # silencio: truncado=True marca a grade como visao_parcial (schedule_source, agora persistido).
    # Retorna (texto_estruturado, flags) com contadores de paginas puladas/suspeitas/truncagem.
    linhas, puladas, suspeitas, por_coordenadas = [], 0, 0, 0
    truncado = doc.page_count > max_pages
    for i, pg in enumerate(doc):
        if i >= max_pages:
            break
        lidas = ler_grade_asc(pg)
        if lidas is not None:
            linhas.extend(lidas); por_coordenadas += 1
            continue
        raw_pg = pg.get_text()
        try:
            png = pg.get_pixmap(dpi=200).tobytes("png")
        except Exception as e:
            print(f"  ERRO render grade pag {i}: {e}"); puladas += 1; continue
        # ate 3 leituras: a leitura reprovada num gate e refeita (o erro da visao varia entre leituras)
        aceita, lida = None, False
        for leitura in range(3):
            out = None
            for attempt in range(3):
                try:
                    out = llm.completar(_SCHED_VISION_PROMPT, temperatura=0.1, imagens=[png]).strip(); break
                except Exception as e:
                    wait = 20 * (attempt + 1)
                    print(f"  ERRO visao grade pag {i} (tentativa {attempt+1}/3): {e}; aguardando {wait}s")
                    time.sleep(wait)
            if not out:
                continue
            lida = True

            # GATE: os horarios (HH:MM) e codigos de sala (LAB X, F04...) da saida devem estar no raw
            raw_n = _norm_conteudo(raw_pg)
            toks = re.findall(r"\d{1,2}:\d{2}|LAB\s*[A-Z]?\s*\d+|\b[A-Z]{1,3}\d{2,3}\b", out)
            if toks:
                # "08:00" da visao e "8:00" no raw sao o mesmo horario: compara sem o zero a esquerda
                ok = sum(1 for t in toks if _norm_conteudo(re.sub(r"^0(\d:)", r"\1", t)) in raw_n or _norm_conteudo(t) in raw_n)
                if ok / len(toks) < 0.75:
                    print(f"  grade pag {i} (leitura {leitura+1}): {100 - ok/len(toks)*100:.0f}% dos tokens da visao fora do raw")
                    continue
            if not _dias_conferem(out, pg):
                print(f"  grade pag {i} (leitura {leitura+1}): dia da semana diverge da coluna da disciplina na pagina")
                continue
            aceita = out; break
        if aceita:
            linhas.append(aceita)
        elif lida:
            print(f"  grade pag {i}: DESCARTADA apos 3 leituras reprovadas (suspeita de erro de leitura)")
            suspeitas += 1
        else:
            puladas += 1
    return "\n".join(linhas), {"paginas": min(doc.page_count, max_pages), "puladas": puladas,
                               "suspeitas": suspeitas, "truncado": truncado, "coordenadas": por_coordenadas}

# ── quadro de vagas de processo seletivo ─────────────────────────────────────────
_SEP_WS = re.compile(r"\s+")

def _norm_ws(s):
    return _SEP_WS.sub(" ", (s or "").lower())

def is_vagas_table(title, text, url):
    # quadro de vagas de processo seletivo: marcador "quadro de vagas" na URL/titulo + corpo com
    # secoes de campus e coluna de vagas. GATED como is_schedule_pdf/is_calendar_pdf.
    marc = re.search(r"quadros?[-_ ]de[-_ ]vagas?", (url + " " + title).lower())
    corpo = (text or "")[:6000].lower()
    tem = ("vagas ofertadas" in corpo or "total de vagas" in corpo
           or ("vagas prova" in corpo and "vagas enem" in corpo) or corpo.count("campus ") >= 2)
    return bool(marc) and tem

def _periodo_from_url(url):
    # periodo do processo seletivo = segmento logo APOS o dominio do ingresso (/AAAA-S/ ou /AAAA/),
    # nao a pasta de upload interna (/wp-content/uploads/sites/N/YYYY/MM/, que e data de upload).
    # retorna "AAAA/S" quando ha semestre, "AAAA" quando so ha o ano, ou None. Fallback preserva o
    # comportamento antigo (qualquer /AAAA-S/ na URL) para nao quebrar quem dependia dele.
    u = url or ""
    m = re.search(r"ingresso\.ifrs\.edu\.br/(20\d{2})(?:-(\d))?/", u)
    if m:
        return f"{m.group(1)}/{m.group(2)}" if m.group(2) else m.group(1)
    m = re.search(r"/(20\d{2})-(\d)/", u)
    return f"{m.group(1)}/{m.group(2)}" if m else None

def structure_vagas_table(text, periodo):
    # estrutura o quadro em UMA linha por curso, amarrando cada curso ao campus da sua secao e
    # incluindo o detalhamento completo (total + prova/ENEM por cota). GATE anti-alucinacao: a
    # linha so sobrevive se o par (curso, total) co-ocorrer numa janela do raw (barra numero
    # atribuido ao campus errado, o erro-classe "611 de Bento").
    per = periodo or "atual"
    prompt = f"""Você recebe o texto extraído de um QUADRO DE VAGAS de processo seletivo do IFRS. A tabela 2D foi achatada na extração, mas o texto tem seções por campus ("Campus X:") e, após cada tabela, uma descrição em prosa por curso com o total de vagas e a distribuição por cota.

Para CADA curso, emita UMA ÚNICA linha (sem quebra de linha interna), no formato:
Campus <CAMPUS> - <Curso> (<turno>, <duração>): <TOTAL> vagas ofertadas no Processo Seletivo {per}. Distribuição: <detalhamento completo de vagas por prova e por ENEM, por cota, como está no texto>.

Regras:
- O <CAMPUS> é o da seção onde o curso aparece. NUNCA troque o campus de um curso.
- <TOTAL> é o número total de vagas do curso.
- Inclua o detalhamento completo (vagas por prova e por ENEM, por cota) exatamente como no texto.
- NÃO invente cursos, campi ou números. Uma linha por curso, sem texto adicional.

TEXTO:
{text}"""
    out = ""
    for _ in range(3):
        try:
            out = llm.completar(prompt, temperatura=0.0, leve=True).strip(); break
        except Exception as e:
            print(f"  ERRO structure vagas: {e}"); time.sleep(20)
    raw_n = _norm_ws(text)
    linhas_ok = []
    for ln in out.split("\n"):
        ln = ln.strip()
        m = re.match(r"campus\s+(.+?)\s*-\s*(.+?)\s*\(.*?\):\s*(\d+)\s*vagas", ln, re.IGNORECASE)
        if not m:
            continue
        curso_n, total = _norm_ws(m.group(2)), m.group(3)
        toks = [t for t in curso_n.split() if len(t) > 3][:3]
        ok = any(total in raw_n[p.start():p.start() + 400] and all(t in raw_n[p.start():p.start() + 400] for t in toks)
                 for p in re.finditer(re.escape(toks[0]), raw_n)) if toks else False
        if ok:
            linhas_ok.append(ln)
    return "\n".join(linhas_ok)

def parse_pdf(pdf_info, content):
    # recebe os bytes ja baixados (o download e o source_hash acontecem no crawler)
    url = pdf_info["url"]
    if not content.startswith(b"%PDF"):
        print(f"  NÃO É PDF: {url}")
        return {"source_url": url, "format_error": True}
    try:
        doc   = fitz.open(stream=content, filetype="pdf")
        title = doc.metadata.get("title", "").strip()
        text  = ""
        for page in doc:
            text += page.get_text()
        is_scanned = len(text.strip()) < MIN_CHARS
        resultado = {
            "source_url": url,
            "title":      title,
            "is_scanned": is_scanned,
            "size_kb":    pdf_info["size_kb"],
            "parent":     pdf_info.get("parent", ""),
        }
        # gate de PII (fail-closed), pela regra unica de pipelines/listas_nomes.py: lista de pessoas nunca
        # entra com os nomes. a do processo seletivo de ingresso fica fora da base (a fonte curada leva ao
        # portal); a de outra origem entra so como aviso de que o resultado saiu, com o link
        decisao, _ = destino(text, url, title) if not is_scanned else (None, None)
        if decisao == "fora":
            doc.close()
            resultado["pii_blocked"] = True
            resultado["text"] = ""
            return resultado
        if decisao == "aviso":
            doc.close()
            resultado["lista_nomes"] = True
            resultado["text"] = aviso_lista(url, title)
            return resultado
        # PDF do portal de outro campus (timbre "Campus X", sem citar Canoas) sai antes de qualquer chamada a LLM
        campus = campus_do_pdf(url, text) if not is_scanned else None
        if campus and not e_canoas(campus):
            doc.close()
            resultado["outro_campus"] = campus
            resultado["text"] = ""
            return resultado

        # grade de horario -> visao (pixelrag); quadro de vagas -> structurer por registro;
        # calendario -> reextracao posicional. Todos com o doc ainda ABERTO (a visao renderiza paginas).
        if not is_scanned and is_schedule_pdf(title, text):
            resultado["is_schedule"] = True
            ano = _grade_ano_raw(text, title)   # ano deterministico do raw (nao da saida da visao)
            vis_text, flags = structure_schedule_vision(doc)
            if vis_text:
                text = vis_text
                if flags["puladas"] or flags["suspeitas"] or flags["truncado"]:
                    resultado["schedule_source"] = "visao_parcial"
                elif flags["coordenadas"] == flags["paginas"]:
                    resultado["schedule_source"] = "coordenadas"
                else:
                    resultado["schedule_source"] = "coordenadas_e_visao" if flags["coordenadas"] else "visao"
            else:
                text = structure_schedule_text(text)  # fallback se a visao nao retornar nada
                resultado["schedule_source"] = "fallback_texto"
            if ano:
                resultado["published_at"] = ano
                resultado["date_source"]  = "conteudo_grade"
            print(f"  [GRADE] {url} -> {resultado['schedule_source']} | ano={ano}"
                  + (f" | {flags}" if vis_text else ""))
        elif not is_scanned and is_vagas_table(title, text, url):
            # quadro de vagas: o LLM estrutura so a secao de Canoas, um registro por curso (gate
            # anti-alucinacao); a dos outros campi e cortada. sem secao de Canoas ou sem registro valido,
            # entra o texto do PDF sem os outros campi, e o PDF ganha source_hash e nao volta no run seguinte
            periodo = _periodo_from_url(url)
            canoas  = "".join(trecho for campus, trecho in secoes_de_campus(text, url) or [] if campus and e_canoas(campus))
            linhas  = structure_vagas_table(canoas, periodo) if canoas else ""
            if linhas:
                resultado["is_vagas"] = True
                text = linhas
            else:
                text = sem_outros_campi(text, url)
            if periodo:
                resultado["published_at"] = periodo.split("/")[0]
                resultado["date_source"]  = "periodo_ingresso"
            print(f"  [VAGAS] {url} -> {len(linhas.splitlines())} cursos de Canoas | periodo={periodo}")
        elif not is_scanned and is_calendar_pdf(url, text):
            # calendario: reextrai por blocos posicionais para amarrar evento ao mes correto
            text, conferencia = structure_calendar_text(extract_calendar_text(doc), tabelas_do_calendario(doc))
            # so o calendario estruturado vira um chunk por evento; o texto cru devolvido numa falha
            # do LLM segue no fatiamento por tamanho. data omitida ou inventada fica no relatorio
            if conferencia is not None:
                resultado["is_calendar"] = True
                resultado["calendar_check"] = conferencia
                if calendario_divergente(conferencia):
                    print(f"  [CALENDARIO] {url} -> datas divergentes do PDF: {conferencia}")
            ano = extract_date_from_text(text)
            if ano:
                resultado["published_at"] = ano
                resultado["date_source"]  = "conteudo_calendario"
        doc.close()
    except Exception as e:
        print(f"  ERRO parse: {e}")
        return None

    resultado["text"] = text.strip() if not is_scanned else ""
    return resultado

def run_pdf_parser(pdfs_dirty, estado):
    print("\n" + "="*60)
    print("FASE 3 — PARSER PDF (parseia os bytes ja baixados pelo crawler)")
    print("="*60)

    PARSED_DIR.mkdir(parents=True, exist_ok=True)
    format_errors = set(json.loads(FORMAT_ERRORS_PATH.read_text(encoding="utf-8"))) if FORMAT_ERRORS_PATH.exists() else set()
    scanned       = set(json.loads(SCANNED_PATH.read_text(encoding="utf-8"))) if SCANNED_PATH.exists() else set()
    pii_conhecidos = set(json.loads(PII_PATH.read_text(encoding="utf-8"))) if PII_PATH.exists() else set()
    print(f"PDFs a processar (novo+mudado): {len(pdfs_dirty)}")

    results, pdf_errors, n_scan, n_fmt, pii_urls, outro_campus_urls = [], [], 0, 0, [], []
    for i, rec in enumerate(pdfs_dirty):
        url = rec["url"]
        result = parse_pdf(rec, rec["content"])
        if not result:
            pdf_errors.append(url); continue
        if result.get("format_error"):
            format_errors.add(url); n_fmt += 1; continue
        if result.get("outro_campus"):
            outro_campus_urls.append(url); continue
        if result.get("pii_blocked"):
            # lista nominal de candidatos barrada pelo gate de PII: nao entra na base e e REGISTRADA
            # para o crawler pular o download nos proximos runs (sem chunk, ela nunca ganha
            # source_hash e voltaria como "nova" sempre). o registro guarda so a URL publica.
            pii_urls.append(url); pii_conhecidos.add(to_drive_view_url(url)); continue
        if result.get("is_scanned"):
            # sem texto extraivel: registra para o crawler pular o download nos proximos runs
            scanned.add(to_drive_view_url(url)); n_scan += 1; continue
        result["source_hash"] = rec["source_hash"]
        results.append(result)
        if (i + 1) % 100 == 0:
            print(f"  parseados {i+1}/{len(pdfs_dirty)}")

    # os tres registros sao versionados no git: escrever ORDENADO os torna deterministicos
    # (list(set) reordenava o json a cada run e sujava o commit semanal do CI com diff falso)
    FORMAT_ERRORS_PATH.write_text(json.dumps(sorted(format_errors), ensure_ascii=False, indent=2), encoding="utf-8")
    SCANNED_PATH.write_text(json.dumps(sorted(scanned), ensure_ascii=False, indent=2), encoding="utf-8")
    PII_PATH.write_text(json.dumps(sorted(pii_conhecidos), ensure_ascii=False, indent=2), encoding="utf-8")

    # RELATORIO DE PARSING (numeros + motivos): torna VISIVEL o que NAO entrou e por que. os motivos
    # transitorios (PII barrado, erro de download/parse) nao ficavam persistidos; agora ficam, com
    # amostras, para diagnosticar sem depender do log da run (fecha parte da "degradacao silenciosa").
    por_estrut = {"vaga": 0, "grade": 0, "calendario": 0, "normal": 0}
    for r in results:
        if r.get("is_vagas"):                              por_estrut["vaga"] += 1
        elif r.get("is_schedule"):                         por_estrut["grade"] += 1
        elif r.get("date_source") == "conteudo_calendario": por_estrut["calendario"] += 1
        else:                                              por_estrut["normal"] += 1
    relatorio = {
        "pdfs_processados": len(pdfs_dirty),
        "parseados_ok": len(results),
        "por_estruturacao": por_estrut,
        "nao_entraram": {"escaneado": n_scan, "erro_formato": n_fmt, "pii_barrado": len(pii_urls),
                         "outro_campus": len(outro_campus_urls), "erro_download_ou_parse": len(pdf_errors)},
        "amostras": {"pii_barrado": pii_urls[:15], "outro_campus": outro_campus_urls[:15],
                     "erro_download_ou_parse": pdf_errors[:15]},
        # leitura que entrou mas pede olho humano: grade que saiu do layout lido pelas coordenadas
        # (caiu na visao) e calendario com data omitida, inventada ou de ano errado em relacao ao PDF
        "a_conferir": {
            "grade_fora_das_coordenadas": [{"url": r["source_url"], "schedule_source": r.get("schedule_source")}
                                           for r in results if r.get("is_schedule") and r.get("schedule_source") != "coordenadas"],
            "calendario_com_datas_divergentes": [{"url": r["source_url"], **r["calendar_check"]} for r in results
                                                 if calendario_divergente(r.get("calendar_check"))],
        },
    }
    (PARSED_DIR / "pdfs_parse_report.json").write_text(
        json.dumps(relatorio, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nParsed: {len(results)} PDFs {por_estrut} | NAO entraram: escaneado={n_scan} "
          f"formato={n_fmt} PII={len(pii_urls)} outro_campus={len(outro_campus_urls)} download/parse={len(pdf_errors)}")
    print(f"  relatorio em {(PARSED_DIR / 'pdfs_parse_report.json')}")

    # enriquecimento de datas (so nos PDFs dirty, nao escaneados)
    print("\nEnriquecendo datas dos PDFs...")
    sem_data_pdf = [p for p in results if "published_at" not in p and not p.get("is_scanned")]
    print(f"PDFs sem data: {len(sem_data_pdf)} de {len(results)}")

    # datas dos pais: da base (estado) + das paginas dirty deste run, para PDFs orfaos herdarem
    parent_dates = {u: e["published_at"] for u, e in estado.items() if e.get("published_at")}
    if PAGES_PARSED_PATH.exists():
        for p in json.loads(PAGES_PARSED_PATH.read_text(encoding="utf-8")):
            if p.get("published_at"):
                parent_dates[p["source_url"]] = p["published_at"]

    for i, doc in enumerate(sem_data_pdf):
        date, source = get_published_at(doc, parent_dates=parent_dates)
        doc["published_at"] = date
        doc["date_source"]  = source
        if (i + 1) % SAVE_INTERVAL == 0:
            PDFS_PARSED_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  datas: {i+1}/{len(sem_data_pdf)} (checkpoint salvo)")

    PDFS_PARSED_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Enriquecimento de PDFs concluído.")
    return results
