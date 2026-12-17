"""Chunker (fase 4): fatia os documentos parseados em chunks com metadata.

Grades de horário viram UM chunk por linha (um professor por chunk), preservando a
granularidade que o retrieval por professor precisa. Também atribui aqui o campus_scope
doc-nível, consumido pelo rerank/cap do serving. O curso de cada trecho é atribuído depois do ingest, em
pipelines/cursos.py, sobre a base inteira.
"""

import json
import re
import unicodedata
from collections import Counter

from langchain_text_splitters import RecursiveCharacterTextSplitter

from pipelines.config import CAMPI_IFRS, CHUNK_SIZE, CHUNKS_DIR, CHUNKS_PATH, INGRESSO_URL, MIN_CHARS, OUTRAS_UNIDADES
from pipelines.urls import to_drive_view_url
from rag.agenda import periodo

_CAMPI_IFRS = ("Alvorada", "Bento Gon", "Caxias", "Erechim", "Farroupilha", "Feliz", "Ibirub",
               "Osório", "Osorio", "Porto Alegre", "Restinga", "Rio Grande", "Rolante", "Sertão",
               "Sertao", "Vacaria", "Veranó", "Verano", "Viamão", "Viamao")

def classify_campus_scope(title, text, url=""):
    # campus_scope="outro" (doc institucional/multi-campus -> penalizado no rerank) SO com marcador
    # EXPLICITO; default None (neutro). ALTA PRECISAO por decisao: um doc de Canoas tagueado errado
    # como "outro" leva -CAMPUS_PENALTY e some do top-15, entao na duvida deixa neutro.
    # 1) NUNCA tagueia doc do site do campus (/canoas/): e Canoas-especifico mesmo que cite a rede
    #    (ex: o relatorio CPA de Canoas menciona varios campi; sem isso ele virava "outro" errado).
    if "/canoas/" in (url or ""):
        return None
    # 2) fora do /canoas/: pega o PDI (titulo "PDI" ou "Plano de Desenvolvimento Institucional") e
    #    docs que enumeram varios campi do IFRS (planos de acao institucionais, etc.).
    t = (title or "").lower()
    head = (text or "")[:3000]
    if t.startswith("pdi") or "plano de desenvolvimento institucional" in head.lower():
        return "outro"
    if sum(1 for c in _CAMPI_IFRS if c in head) >= 4:
        return "outro"
    return None

# NOTA: aqui existiu um "refino POR CHUNK do campus_scope" (refinar_campus_scope) que liberava do
# "outro" os chunks de secoes de Canoas dentro de docs institucionais (ex: o Quadro 5.3 de vagas do
# PDI). Foi REMOVIDO em jul/2026 por ter um unico consumidor vivo (recuperar o Quadro 5.3 para o caso
# total-vagas-campus) e um bug de fronteira (chunk com a cauda do campus anterior liberado como
# Canoas, vazando o subtotal de Bento Gonçalves). Detalhes e como reintroduzir em CLAUDE.md, secao
# "Solucoes removidas". O escopo de campus hoje e so o doc-nivel (classify_campus_scope) + o cap.

splitter = RecursiveCharacterTextSplitter(
    chunk_size=CHUNK_SIZE,
    chunk_overlap=int(CHUNK_SIZE * 0.2),
    length_function=len,
)

def chunk_document(text, metadata, por_linha=False):
    # por_linha: grade de horario -> UM chunk por linha (um professor por chunk). Preserva a
    # granularidade que o retrieval por professor precisa; o chunker por tamanho re-densificaria
    # (varios professores num chunk), que foi justamente o gargalo do recall das grades.
    if por_linha:
        return [{"text": ln.strip(), **metadata} for ln in text.split("\n") if ln.strip()]
    if len(text) <= CHUNK_SIZE:
        return [{"text": text, **metadata}]
    parts = splitter.split_text(text)
    return [{"text": part, **metadata} for part in parts]

def _sem_acento(texto):
    return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()

# unidade do IFRS nomeada como "Campus X" ou "Campus Avançado X" (titulo de pagina, timbre de PDF), sobre o texto
# sem acento e minusculo
_UNIDADE_NOMEADA = re.compile(r"\bcampus\s+(?:avancado\s+)?(" + "|".join(
    re.escape(nome) for nome in sorted({_sem_acento(u) for u in CAMPI_IFRS + OUTRAS_UNIDADES}, key=len, reverse=True))
    + r")\b")
_NOME_DA_UNIDADE = {_sem_acento(unidade): unidade for unidade in CAMPI_IFRS + OUTRAS_UNIDADES}

# cabecalho da secao de um campus nos editais de ingresso multi-campus: o marcador do quadro de vagas
# ("Campus Canoas (a descricao das vagas esta apos a tabela)", "Campus Alvorada: A descricao da tabela
# encontra-se ao final") ou a linha "Campus <campus do IFRS>:" sozinha. o inicio de um ANEXO encerra a secao
_CABECALHO_VAGAS = re.compile(
    r"(?m)^[ \t]*Campus ([A-ZÁÉÍÓÚÂÊÔÃÕÇ][^\n:(,]{1,40}?)[ \t]*:?[ \t]*\(?[ \t]*[Aa] descri")
_CABECALHO_LINHA = re.compile(r"(?m)^[ \t]*Campus ([A-ZÁÉÍÓÚÂÊÔÃÕÇ][^\n:(,]{1,40}?)[ \t]*:[ \t]*$")
_INICIO_ANEXO = re.compile(r"(?m)^[ \t]*ANEXO [IVXL]+\b")

# no portal de ingresso, a linha que e so "Campus <unidade do IFRS>", em qualquer caixa e sem dois-pontos ("  CAMPUS
# ALVORADA" dos relatorios de candidatos por vaga, "Campus Alvorada " dos quadros de vagas nao preenchidas) tambem
# abre secao, com ao menos MIN_UNIDADES_POR_LINHA unidades distintas (o mesmo minimo da linha "Campus X:")
MIN_UNIDADES_POR_LINHA = 4

def _campus_do_ifrs(nome):
    return nome.startswith("Canoas") or any(nome.startswith(c) for c in _CAMPI_IFRS)

def _cabecalhos_de_unidade(text):
    """Linhas do texto que sao so o nome de uma unidade do IFRS ("  CAMPUS ALVORADA", "Campus Bento Gonçalves ").

    Args:
        text: texto do documento.

    Returns:
        Lista de (posicao do inicio da linha no texto, nome da unidade como em CAMPI_IFRS e OUTRAS_UNIDADES).
    """
    cabecalhos = []
    for linha in re.finditer(r"(?m)^.*$", text):
        achado = re.fullmatch(r"\s*" + _UNIDADE_NOMEADA.pattern + r"\s*", _sem_acento(linha.group()))
        if achado:
            cabecalhos.append((linha.start(), _NOME_DA_UNIDADE[achado.group(1)]))
    return cabecalhos

def _fatiar(text, cabecalhos):
    # secoes [(inicio, campus ou None, trecho)] cortadas em cada cabecalho e no inicio de cada ANEXO; o cabecalho do
    # mesmo campus da secao aberta (a tabela que continua na pagina seguinte) nao abre outra secao
    cortes = sorted(cabecalhos + [(anexo.start(), None) for anexo in _INICIO_ANEXO.finditer(text)],
                    key=lambda corte: corte[0])
    unicos = []
    for pos, campus in cortes:
        if campus and unicos and unicos[-1][1] and _sem_acento(unicos[-1][1]) == _sem_acento(campus):
            continue
        unicos.append((pos, campus))
    secoes = [(0, None, text[:unicos[0][0]])]
    for posicao, (pos, campus) in enumerate(unicos):
        fim = unicos[posicao + 1][0] if posicao + 1 < len(unicos) else len(text)
        secoes.append((pos, campus, text[pos:fim]))
    return [(inicio, campus, trecho) for inicio, campus, trecho in secoes if trecho.strip()]

def _linhas_de_canoas_cortadas(text, secoes):
    # inicio de cada linha que cita Canoas e cai numa secao de outro campus
    cortadas = [(inicio, inicio + len(trecho)) for inicio, campus, trecho in secoes if campus and not e_canoas(campus)]
    return {linha.start() for linha in re.finditer(r"(?m)^.*$", text) if "canoas" in _sem_acento(linha.group())
            and any(inicio <= linha.start() < fim for inicio, fim in cortadas)}

def secoes_de_campus(text, url=""):
    """Divide um documento multi-campus em secoes por campus, cortando no cabecalho de cada campus e em cada ANEXO.

    O corte vem ANTES do fatiamento por tamanho, entao nenhum chunk mistura dois campi (o bug de fronteira do antigo
    refino por chunk). Exige 2 campi pelo marcador do quadro de vagas, ou 4 pela linha "Campus X:" (um livro com
    titulos "Campus Sertao:" nao e edital). No portal de ingresso, soma a linha que e so "Campus <unidade>"
    (_cabecalhos_de_unidade), com MIN_UNIDADES_POR_LINHA unidades distintas, desde que ela nao corte linha que cita
    Canoas: na lista de locais de prova a linha e o nome de um local, e o de Canoas ficaria debaixo do campus
    anterior.

    Args:
        text: texto do documento.
        url: endereco do documento; a linha "Campus <unidade>" so conta no portal de ingresso.

    Returns:
        Lista de (campus ou None, trecho) na ordem do documento, ou None quando o documento nao tem secoes de campus.
    """

    # marcador do quadro de vagas, ou a linha "Campus X:"
    cabecalhos = [(m.start(), m.group(1).strip()) for m in _CABECALHO_VAGAS.finditer(text)]
    if len({c for _, c in cabecalhos}) < 2:
        cabecalhos = [(m.start(), m.group(1).strip()) for m in _CABECALHO_LINHA.finditer(text)
                      if _campus_do_ifrs(m.group(1).strip())]
        if len({c for _, c in cabecalhos}) < 4:
            cabecalhos = []

    # no portal, a linha "Campus <unidade>" sozinha, se nao cortar linha que cita Canoas
    if (url or "").startswith(INGRESSO_URL):
        por_linha = _cabecalhos_de_unidade(text)
        if len({campus for _, campus in por_linha}) >= MIN_UNIDADES_POR_LINHA:
            sem_ela = _linhas_de_canoas_cortadas(text, _fatiar(text, cabecalhos) if cabecalhos else [])
            if _linhas_de_canoas_cortadas(text, _fatiar(text, cabecalhos + por_linha)) <= sem_ela:
                cabecalhos = cabecalhos + por_linha
    return [(campus, trecho) for _, campus, trecho in _fatiar(text, cabecalhos)] if cabecalhos else None

def e_canoas(campus):
    return campus.lower().startswith("canoas")

def campus_citado(texto):
    # campus do IFRS que o texto nomeia como "Campus X" (ex: o titulo "1a CHAMADA | Campus Alvorada - Processo
    # Seletivo IFRS 2025/1" de uma pagina do portal de ingresso), ou None
    for achado in re.finditer(r"Campus\s+([A-ZÁÉÍÓÚÂÊÔÃÕÇ][^|\-–,()\n]{1,40})", texto or ""):
        nome = achado.group(1).strip()
        if _campus_do_ifrs(nome):
            return nome
    return None

# estrutura do portal de ingresso que liga uma pagina a um campus: o campo da pagina de curso (o nome do campus
# na linha seguinte) e o endereco /<periodo>/campus/<campus>/
_CAMPO_DO_CURSO = re.compile(r"(?mi)^[ \t]*Curso oferecido no Campus:[ \t]*\n?[ \t]*([^\n]+?)[ \t]*$")
_URL_DE_CAMPUS = re.compile(r"^[^/]+/campus/([^/]+)/")
LINHAS_DO_TIMBRE = 12

def _unidade_nomeada(trecho, inteiro):
    # "canoas" quando o documento inteiro cita Canoas; senao a primeira unidade nomeada "Campus X" no trecho
    if "canoas" in _sem_acento(inteiro):
        return "canoas"
    achado = _UNIDADE_NOMEADA.search(_sem_acento(trecho))
    return achado.group(1) if achado else None

def outra_unidade_nomeada(texto):
    # unidade do IFRS que o texto nomeia como "Campus X" sem citar Canoas ("PS CAMPUS VIAMÃO - Publicação..."); None caso contrario
    unidade = _unidade_nomeada(texto or "", texto or "")
    return None if unidade == "canoas" else unidade

def campus_da_pagina(url, titulo, texto):
    """Campus a que uma pagina do portal de ingresso pertence, pela estrutura do portal.

    Args:
        url: endereco da pagina.
        titulo: titulo da pagina.
        texto: texto extraido da pagina.

    Returns:
        O campus do campo da pagina de curso ou do endereco, como a pagina o escreve ("Farroupilha", "riogrande");
        sem eles, a unidade nomeada "Campus X" no titulo ("zona norte"), ou "canoas" quando o titulo cita Canoas.
        None quando a pagina nao e do portal de ingresso ou nao pertence a um campus so (listagem, edital geral).
    """
    if not (url or "").startswith(INGRESSO_URL):
        return None
    achado = _CAMPO_DO_CURSO.search(texto or "") or _URL_DE_CAMPUS.match(url[len(INGRESSO_URL):])
    if achado:
        return achado.group(1).strip()
    return _unidade_nomeada(titulo or "", titulo or "")

def campus_do_pdf(url, texto):
    """Campus a que um PDF do portal de ingresso pertence, pelo timbre ou pelo titulo.

    Args:
        url: endereco do PDF.
        texto: texto extraido do PDF.

    Returns:
        A unidade nomeada numa das primeiras LINHAS_DO_TIMBRE linhas com texto, numa linha so com "Campus X" (o
        timbre) ou numa linha toda em maiusculas (o titulo, "... NO CAMPUS ZONA NORTE"), como "porto alegre" ou
        "viamao"; "canoas" quando o PDF cita Canoas em qualquer ponto; None quando o PDF nao e do portal de ingresso
        ou nenhuma dessas linhas nomeia campus (edital geral, frase do corpo que cita um campus).
    """
    if not (url or "").startswith(INGRESSO_URL):
        return None
    if "canoas" in _sem_acento(texto):
        return "canoas"
    for linha in [linha.strip() for linha in (texto or "").splitlines() if linha.strip()][:LINHAS_DO_TIMBRE]:
        achado = _UNIDADE_NOMEADA.search(_sem_acento(linha))
        if not achado:
            continue
        so_o_campus = re.fullmatch(r"campus\s+(?:avancado\s+)?" + re.escape(achado.group(1)) + r"[\s.,;:()\-]*",
                                   _sem_acento(linha))
        if so_o_campus or not re.search(r"[a-zà-ÿ]", linha):
            return achado.group(1)
    return None

def sem_outros_campi(text, url=""):
    # texto de um documento multi-campus sem as secoes dos outros campi: fica a de Canoas e o que nao
    # pertence a campus nenhum (corpo do edital, anexos). sem secoes reconhecidas, o texto volta inteiro
    secoes = secoes_de_campus(text, url)
    if not secoes:
        return text
    return "".join(trecho for campus, trecho in secoes if campus is None or e_canoas(campus))

_MESES_CAL = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
              "setembro", "outubro", "novembro", "dezembro")
_ANO_CAL = re.compile(r"(?i)^\s*ano do calend[aá]rio:\s*(20\d{2})")
_MES_DE = re.compile(r"\bde (" + "|".join(_MESES_CAL) + r")\b(?: de (20\d{2}))?")
_MES_SOLTO = re.compile(r"\b(" + "|".join(_MESES_CAL) + r")\b(?:.*?\b(20\d{2})\b)?")

def _mes_do_evento(linha, ano):
    # mes e ano em que o evento comeca: o da data que fecha a linha ("Curso: 18 de janeiro a 04 de fevereiro de 2027");
    # sem ela, o da primeira data da linha ("27 de junho de 2026") e, sem "de <mes>", o primeiro mes citado
    lido = periodo(linha.rsplit(":", 1)[-1])
    if lido:
        return f"{_MESES_CAL[lido[0].month - 1]} de {lido[0].year}"
    baixa = linha.lower()
    achado = _MES_DE.search(baixa) or _MES_SOLTO.search(baixa)
    if not achado:
        return None
    return f"{achado.group(1)} de {achado.group(2) or ano}"

def chunks_de_calendario(text, metadata):
    """Fatia um calendario academico estruturado em um chunk por evento.

    Cada chunk e buscado pela frase do proprio evento (texto_busca, o que e embedado) e entregue ao
    contexto com o bloco do mes inteiro (text). O evento pontual casa forte com a pergunta, e a
    pergunta de conjunto (feriados do ano, eventos de novembro) recebe o mes completo.

    Args:
        text: saida do structure_calendar_text, um evento por linha apos "Ano do calendario: AAAA".
        metadata: metadata comum do documento.

    Returns:
        Lista de chunks; eventos do mesmo mes compartilham o mesmo text.
    """

    # ano do calendario e eventos unicos, na ordem do documento
    linhas = [ln.strip() for ln in text.split("\n") if ln.strip()]
    ano = next((m.group(1) for m in map(_ANO_CAL.match, linhas) if m), metadata.get("published_at"))
    cabecalho = f"Calendário acadêmico {ano} do Campus Canoas"
    eventos = list(dict.fromkeys(ln for ln in linhas if not _ANO_CAL.match(ln)))

    # bloco de cada mes, com o cabecalho do calendario
    por_mes = {}
    for evento in eventos:
        por_mes.setdefault(_mes_do_evento(evento, ano), []).append(evento)
    blocos = {mes: (f"{cabecalho}, eventos de {mes}:\n" if mes else f"{cabecalho}:\n") + "\n".join(lista)
              for mes, lista in por_mes.items()}
    return [{**metadata, "text": blocos[_mes_do_evento(evento, ano)], "texto_busca": f"{cabecalho}: {evento}"}
            for evento in eventos]

# linha que e so uma data ou o inicio de um periodo ("09/04/2026", "09/04 a", "21/04/2026")
_DATA_EVENTO = re.compile(r"^\d{2}/\d{2}(?:/\d{4})?(?:\s+a)?$")
MIN_EVENTOS_CRONOGRAMA = 8

def eventos_de_cronograma(text):
    """Le os eventos de um cronograma, em que cada data ou periodo ocupa linhas proprias antes do evento.

    Args:
        text: texto extraido da pagina.

    Returns:
        Lista de (datas, linhas): a data ou o periodo do evento ("09/04 a 21/04/2026") e as linhas de texto
        dele ate a proxima data.
    """
    eventos, datas = [], []
    for linha in (ln.strip() for ln in text.split("\n")):
        if not linha:
            continue
        if _DATA_EVENTO.match(linha):
            datas.append(linha)
        elif datas:
            eventos.append((" ".join(datas), [linha]))
            datas = []
        elif eventos:
            eventos[-1][1].append(linha)
    return eventos

# linhas do comeco de um evento em que se procura rotulo de trilha, e repeticoes que fazem de uma linha um rotulo
LINHAS_DE_ROTULO = 3
MIN_REPETICOES_DE_ROTULO = 3

def rotulos_de_trilha(eventos):
    """Linhas que se repetem no comeco de varios eventos de um cronograma ("PS Regular", "PS Indígena").

    Args:
        eventos: saida de eventos_de_cronograma.

    Returns:
        Conjunto das linhas que aparecem entre as LINHAS_DE_ROTULO primeiras de ao menos MIN_REPETICOES_DE_ROTULO
        eventos: sao rotulo de trilha ou pedaco solto de descricao, nunca o nome de um evento.
    """
    contagem = Counter(linha for _, linhas in eventos for linha in linhas[:LINHAS_DE_ROTULO])
    return {linha for linha, repeticoes in contagem.items() if repeticoes >= MIN_REPETICOES_DE_ROTULO}

def nome_do_evento(linhas, rotulos):
    """Nome de um evento de cronograma, com os rotulos de trilha que o antecedem.

    Args:
        linhas: linhas de texto do evento, na ordem da pagina.
        rotulos: saida de rotulos_de_trilha.

    Returns:
        (rotulos que abrem o evento, nome): o nome e a primeira linha que nao e rotulo; evento so de rotulos
        devolve a primeira linha como nome.
    """
    abertura = []
    for linha in linhas:
        if linha not in rotulos:
            return abertura, linha
        abertura.append(linha)
    return [], linhas[0]

def chunks_de_cronograma(text, title, metadata):
    """Fatia um cronograma em um chunk por evento.

    Cada chunk e buscado pela frase do proprio evento (texto_busca: o titulo da pagina, a data e o nome do
    evento) e entregue ao contexto com o cronograma inteiro (text), como os eventos do calendario: a pergunta
    sobre uma etapa casa com o evento, e o modelo recebe junto as outras datas do processo.

    Args:
        text: texto extraido da pagina.
        title: titulo da pagina, que nomeia o processo ("Cronograma - Processo Seletivo IFRS 2026/2").
        metadata: metadata comum da pagina.

    Returns:
        Lista de chunks, todos com o mesmo text; vazia quando a pagina tem menos de MIN_EVENTOS_CRONOGRAMA eventos.
    """
    eventos = eventos_de_cronograma(text)
    if len(eventos) < MIN_EVENTOS_CRONOGRAMA:
        return []

    # a frase de busca leva os rotulos de trilha que abrem o evento ("PS Regular") e o nome dele
    rotulos = rotulos_de_trilha(eventos)
    cronograma = f"{title}\n{text}"
    chunks = []
    for datas, linhas in eventos:
        abertura, nome = nome_do_evento(linhas, rotulos)
        chunks.append({**metadata, "text": cronograma, "texto_busca": f"{title}: {datas} {' '.join(abertura + [nome])}"})
    return chunks

def chunks_de_pdf(pdf):
    # chunks de um PDF parseado, com o metadata que o ingest persiste
    url = to_drive_view_url(pdf["source_url"])
    base_meta = {
        "source_url":   url,
        "title":        pdf["title"],
        "type":         "pdf",
        "published_at": pdf.get("published_at"),
        "source_hash":  pdf.get("source_hash"),
    }
    # lista de pessoas: um chunk so, o aviso sem nomes, marcado para a migracao e a auditoria o reconhecerem
    if pdf.get("lista_nomes"):
        return [{**base_meta, "lista_nomes": True, "text": pdf["text"]}]
    # quadro de vagas: um chunk por curso de Canoas, o unico campus que o parser estrutura; linha de
    # outro campus nao entra. o campus esta EXPLICITO em cada linha e cada chunk e um curso atomico
    if pdf.get("is_vagas"):
        return [{**base_meta, "text": ln.strip()} for ln in pdf["text"].split("\n") if "canoas" in ln.lower()]
    metadata = {**base_meta, "campus_scope": classify_campus_scope(pdf["title"], pdf["text"], url)}
    # grade de horario: leva os marcadores para o metadata (persistidos no upsert). nao e so o
    # switch de parse: na base, is_schedule permite auditar/filtrar as grades e schedule_source
    # (visao/visao_parcial/fallback_texto) sinaliza grade incompleta ou degradada, o que o texto
    # do chunk sozinho nao revela (uma grade parcial parece completa, so com menos professores).
    if pdf.get("is_schedule"):
        metadata["is_schedule"]     = True
        metadata["schedule_source"] = pdf.get("schedule_source")
        return chunk_document(pdf["text"], metadata, por_linha=True)
    # calendario estruturado que nao cabe num chunk: um chunk por evento; o que cabe ja e uma unidade
    if pdf.get("is_calendar"):
        metadata["is_calendar"] = True
        if len(pdf["text"]) > CHUNK_SIZE:
            return chunks_de_calendario(pdf["text"], metadata)
        return chunk_document(pdf["text"], metadata)

    # edital multi-campus: entram o corpo sem campus e a secao de Canoas, fatiados a parte; a secao de
    # outro campus e cortada. cada chunk da secao de Canoas leva o nome do campus no texto (o pedaco de
    # continuacao de um curso deixa de ficar sem campus)
    # documento do site de Canoas nunca e dividido (mesma regra do classify_campus_scope)
    secoes = None if "/canoas/" in url else secoes_de_campus(pdf["text"], url)
    if not secoes:
        return chunk_document(pdf["text"], metadata)
    # o cabecalho curto antes do primeiro campus (o titulo do relatorio de candidatos por vaga, abaixo de MIN_CHARS) vai
    # em cada chunk de Canoas, e nao sozinho: o titulo solto casaria com a pergunta e a secao ficaria sem o assunto
    cabecalho = ""
    if secoes[0][0] is None and len(secoes[0][1].strip()) < MIN_CHARS and any(
            campus and e_canoas(campus) for campus, _ in secoes):
        cabecalho = secoes[0][1].strip() + "\n"
        secoes = secoes[1:]
    chunks = []
    for campus, trecho in secoes:
        if campus is None:
            chunks.extend(chunk_document(trecho, metadata))
        elif e_canoas(campus):
            for c in chunk_document(trecho, {**metadata, "campus_scope": None}):
                c["text"] = f"[Edital, seção do Campus {campus}]\n{cabecalho}{c['text']}"
                chunks.append(c)
    return chunks

def chunks_de_planilha(sheet):
    # a planilha e uma LISTA DE REGISTROS (o structure_sheet produz uma frase por linha, um por
    # professor/setor, ja com o assunto da planilha e o cabecalho da secao, para cada chunk se sustentar
    # sozinho), entao cada registro vira seu proprio chunk (por_linha=True). Sem isso, o splitter por
    # tamanho empacota ~20 registros num chunk de 4000 chars, e uma consulta a UM registro ("contato do
    # professor X") disputa dentro do blocao e o dado certo nao chega ao contexto (mesmo motivo do
    # por_linha da grade)
    metadata = {
        "source_url":   sheet["source_url"],
        "title":        sheet["title"],
        "type":         "sheet",
        "published_at": sheet.get("published_at"),
        "source_hash":  sheet.get("source_hash"),
        "campus_scope": classify_campus_scope(sheet.get("title", ""), sheet["text"], sheet["source_url"]),
    }
    return chunk_document(sheet["text"], metadata, por_linha=True)

def run_chunker(pages_parsed, pdfs_parsed, sheets_parsed):
    print("\n" + "="*60)
    print("FASE 4 — CHUNKER")
    print("="*60)

    CHUNKS_DIR.mkdir(parents=True, exist_ok=True)
    chunks = []

    # processa páginas HTML
    for page in pages_parsed:
        metadata = {
            "source_url":   page["source_url"],
            "title":        page["title"],
            "type":         "html",
            "published_at": page.get("published_at"),
            "source_hash":  page.get("source_hash"),
            "campus_scope": classify_campus_scope(page["title"], page["text"], page["source_url"]),
        }
        # lista de pessoas: um chunk so, o aviso sem nomes, marcado
        if page.get("lista_nomes"):
            chunks.append({**metadata, "lista_nomes": True, "text": page["text"]})
            continue
        # cronograma (de processo seletivo, de matricula) vira um chunk por evento; o resto, o fatiamento por tamanho
        cronograma = []
        if "cronograma" in (page["source_url"] + " " + page["title"]).lower():
            cronograma = chunks_de_cronograma(page["text"], page["title"], metadata)
        chunks.extend(cronograma or chunk_document(page["text"], metadata))

    # processa PDFs (ignora escaneados)
    for pdf in pdfs_parsed:
        if not pdf["is_scanned"]:
            chunks.extend(chunks_de_pdf(pdf))

    # processa planilhas (Google Sheets estruturados em registros)
    for sheet in sheets_parsed:
        chunks.extend(chunks_de_planilha(sheet))

    CHUNKS_PATH.write_text(json.dumps(chunks, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Total de chunks: {len(chunks)}")
    print(f"Salvo: {len(chunks)} chunks em {CHUNKS_PATH}")
    return chunks
