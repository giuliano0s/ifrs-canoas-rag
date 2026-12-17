import hashlib
from collections import namedtuple
from functools import lru_cache
import json
import logging
import os
import re
import sys
from dotenv import load_dotenv
from upstash_vector import Index
from google import genai as google_genai
from google.genai import errors as genai_errors
from rag import llm
from rag.agenda import marcar_eventos, primeiro_dia
from rag.ancoragem import ancorada, datas, normalizar, trechos_de_data
from rag.cursos_escopo import curso_da_query, nome_curso
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

load_dotenv()

# logger do modulo: quem roda decide o nivel (ui.app local e o eval ligam DEBUG para ver o
# dump do retrieval; no serverless nada e configurado, entao so WARNING+ chega ao log da
# plataforma e a pergunta do usuario nao vaza para o log de funcao)
logger = logging.getLogger(__name__)

# configurações
UPSTASH_ENDPOINT = os.getenv("UPSTASH_ENDPOINT")
UPSTASH_API_KEY = os.getenv("UPSTASH_API_KEY")
GEMINI_API_KEY_T1 = os.getenv("GEMINI_API_KEY_T1")
AGENT_NAME = "agente-ifrs"
ALPHA = 0.7 # score personalizado
MIN_YEAR = 2020
MIN_SCORE = 0.60 # score minimo do upstash para um chunk entrar no contexto
FETCH_K = 60 # chunks coletados do upstash por similaridade (pool do rerank). 60 (nao 30) para o
             # rerank por campus/data alcancar docs de Canoas que ficam alem do top-30 quando docs
             # institucionais do IFRS (ex: PDI multi-campus) dominam a similaridade crua da query.
CONTEXT_K = 15 # chunks que de fato vao ao contexto do modelo, apos o rerank
# escopo de campus: sem ancorar a query (o anchor "IFRS Campus Canoas" inflava docs institucionais
# e enterrava a resposta certa em queries de professor); o rerank penaliza docs de fora de Canoas
CAMPUS_PENALTY = 0.35 # penalidade no rerank para chunks fora de Canoas (metadata campus_scope="outro");
                      # 0.35 (nao 0.20) para excluir do contexto o institucional que domina o pool
                      # (o PDI vazava 1 chunk a 0.20 numa query de salas; a 0.30+ some)
CAMPUS_OUTRO_MAX = 0  # teto de chunks campus_scope="outro" (institucional/multi-campus, ex: PDI) no
                      # contexto final. a penalidade so REBAIXA o "outro"; ele ainda sobrava no top-15
                      # e vazava (Torre Norte etc.) em parte das respostas de salas. este cap o EXPULSA
                      # do contexto (0 = nenhum): a base e toda de Canoas, institucional nao responde daqui.
# o "outro" sai ja na busca: sem o filtro, o PDI ocupava ate 57 dos 60 lugares do pool numa query de
# salas, e a trava acima deixava o contexto com 3 trechos. o chunk de Canoas nao grava o campo
CAMPUS_FILTRO = "HAS NOT FIELD campus_scope OR campus_scope != 'outro'"
CANDIDATOS_K = 1000  # candidatos pedidos ao Upstash so com id e score (1000 e o teto dele), antes de buscar o
                     # metadata dos FETCH_K melhores: a busca do indice e aproximada, pedindo pouco ela perde
                     # vizinhos, e mais ainda os de documento regravado. contra a busca exata sobre a base
                     # inteira, em 200 consultas reais (17/12/2026): com 300, recall@60 medio de 98,8% e minimo
                     # de 48%; com 1000, 99,8% e 92%, por +37 ms
Hit = namedtuple("Hit", "id score metadata")
CURSO_PENALTY = 0.35  # penalidade no rerank para chunk de curso DIFERENTE do citado na pergunta
                      # (metadata curso_escopo), SEM cap: doc de outro curso pode ser pertinente, entao
                      # so desce, nao e expulso. medido em 07/11/2026 nas 130 buscas reais do golden e do
                      # controle com as etiquetas de pipelines/cursos.py: documento do gabarito no
                      # contexto igual a 0.20 (20/20 com curso, 84/87 sem), trechos do proprio curso
                      # 223 -> 227 e de outro curso rotulado 4 -> 0
# modelo de GERAÇÃO do atendimento (tabela PERFIS em rag/llm.py). Exposto aqui porque o eval e a
# telemetria carimbam cada registro com o modelo que o gerou.
MODEL = llm.modelo_ativo()

# dado do contexto que liga o raciocinio na chamada que escreve a resposta: trecho de calendario, de
# grade de horarios ou de evento datado (cronograma do ingresso e fontes curadas, buscados pela frase
# do evento), as perguntas em que o 6 com raciocinio errou menos que o 5.6 no A/B de 21/10/2026.
# nome da regra -> campo do metadata que a dispara
REGRAS_RACIOCINIO = {"calendario": "is_calendar", "grade": "is_schedule", "evento_datado": "texto_busca"}

# clientes: o index do Upstash e o cliente Gemini do EMBEDDING. O embedding NUNCA acompanha a troca
# de provedor de geração (a base foi embeddada com gemini-embedding-001; outro espaço vetorial a
# invalidaria). A geração passa pelo rag.llm.
index = Index(url=UPSTASH_ENDPOINT, token=UPSTASH_API_KEY)
google_client = google_genai.Client(api_key=GEMINI_API_KEY_T1)

# carrega prompt do agente + carimbo de versao (hash do conteudo, igual ao do eval): identifica
# em cada registro/telemetria qual versao do prompt gerou aquela resposta
_prompt_path = os.path.join(os.path.dirname(__file__), f"../data/info/{AGENT_NAME}.txt")
with open(_prompt_path, "r", encoding="utf-8") as f:
    agent_prompt = f.read()
PROMPT_VERSAO = hashlib.sha256(agent_prompt.encode("utf-8")).hexdigest()[:12]

# lista de cursos atuais, injetada no prompt: o agente corrige "curso inexistente" -> curso real
_cursos_path = os.path.join(os.path.dirname(__file__), "../data/info/cursos_atuais.json")
try:
    with open(_cursos_path, "r", encoding="utf-8") as f:
        dados = json.load(f)
        cursos_atuais = ", ".join(dados.get("cursos_com_nivel") or dados.get("cursos", []))
except Exception:
    cursos_atuais = "(lista indisponivel)"


def _safe(s):
    # protege as mensagens de log contra caracteres fora do encoding do console (Windows cp1252)
    enc = sys.stdout.encoding or "utf-8"
    return str(s).encode(enc, errors="replace").decode(enc)


# a ferramenta de busca exposta ao modelo vive em rag.llm (FERRAMENTA_BUSCA), descrita em JSON
# Schema neutro, porque cada provedor a declara no formato dele.


def search(query, top_k):
    for attempt in range(3):
        try:
            result = google_client.models.embed_content(
                model="gemini-embedding-001",
                contents=query
            )
            vector = result.embeddings[0].values

            # busca larga e leve (so id e score) e metadata so dos top_k melhores, na ordem do score
            candidatos = index.query(vector=vector, top_k=max(top_k, CANDIDATOS_K), filter=CAMPUS_FILTRO)[:top_k]
            completos = index.fetch(ids=[h.id for h in candidatos], include_metadata=True)
            return [Hit(h.id, h.score, c.metadata) for h, c in zip(candidatos, completos) if c]
        except genai_errors.APIError as e:
            # rate limit (429) do Gemini: espera e tenta de novo; qualquer outro erro sobe.
            # esgotadas as tentativas, devolve vazio e o agente responde que nao encontrou.
            if e.code != 429:
                raise
            wait = 30 * (attempt + 1)
            logger.warning(f"rate limit do embedding, aguardando {wait}s")
            time.sleep(wait)
    return []


def _selecionar(hits, min_score=MIN_SCORE, top_n=CONTEXT_K):
    # seleciona o top_n por score (hits ja vem reordenados pelo rerank), com TETO de slots "outro":
    # a penalidade de rerank rebaixa o institucional, este cap o EXPULSA do contexto (fecha o vazamento
    # do PDI nas salas). ao pular um "outro" excedente, o proximo chunk de Canoas ocupa a vaga.
    filtered, n_outro, vistos = [], 0, set()
    for h in hits:
        if h.score < min_score:
            continue
        # eventos do mesmo mes de um calendario compartilham o texto; repetido nao ocupa outra vaga
        chave = ((h.metadata or {}).get("source_url"), (h.metadata or {}).get("text"))
        if chave in vistos:
            continue
        vistos.add(chave)
        if (h.metadata or {}).get("campus_scope") == "outro":
            if n_outro >= CAMPUS_OUTRO_MAX:
                continue
            n_outro += 1
        filtered.append(h)
        if len(filtered) >= top_n:
            break
    return filtered


def _em_ordem_cronologica(hits):
    # os blocos de um mesmo calendario (um por mes) chegam na ordem da similaridade, com novembro antes de
    # outubro; aqui eles trocam de lugar entre si, nas vagas que ja ocupam, para o modelo ler os meses em
    # sequencia. os outros trechos nao saem do lugar. bloco sem evento datado fica por ultimo
    vagas = {}
    for posicao, h in enumerate(hits):
        if (h.metadata or {}).get("is_calendar"):
            vagas.setdefault(h.metadata.get("source_url"), []).append(posicao)
    ordenados = list(hits)
    for posicoes in vagas.values():
        blocos = sorted((hits[posicao] for posicao in posicoes),
                        key=lambda h: primeiro_dia(h.metadata.get("text")) or date.max)
        for posicao, bloco in zip(posicoes, blocos):
            ordenados[posicao] = bloco
    return ordenados


def _montar_contexto(filtered, hoje=None):
    # texto dos trechos escolhidos, cada um com o cabecalho da fonte. com a data do pedido, cada linha de
    # evento datado leva a situacao dela em relacao a hoje (rag.agenda); sem a data, o texto vai como esta na base
    context = ""
    sources = {}
    source_years = {}  # n -> ano (int) da fonte, consumido pelo guard de ressalva temporal
    seen_urls = {}
    counter = 1

    for h in filtered:
        url = h.metadata["source_url"]

        # deduplica URLs no índice de fontes e guarda o ano da fonte (published_at) por número
        if url not in seen_urls:
            seen_urls[url] = counter
            sources[counter] = url
            try:
                source_years[counter] = int(h.metadata.get("published_at"))
            except (TypeError, ValueError):
                source_years[counter] = None
            counter += 1

        source_num = seen_urls[url]
        published_at = h.metadata.get("published_at") or "data desconhecida"
        # rotula o curso do doc (quando curso-especifico) no MESMO cabecalho do trecho, junto do
        # Data:, para o agente atribuir a regra ao curso certo (ex: nao apresentar regra de TCC da
        # GPI como se fosse do TADS). trecho de varios cursos (metadata cursos) leva a lista; doc neutro,
        # nenhum rotulo.
        rotulo_curso = rotulo_de_curso(h.metadata)
        context += f"[{source_num}] Fonte: {url} | Data: {published_at}{rotulo_curso}\n"
        context += _texto_do_trecho(h.metadata, hoje) + "\n\n"

    return context, sources, source_years


def _datas_soltas(metadata):
    # trecho em que a linha que e so uma data e um evento: o cronograma por evento e a fonte curada, buscados
    # pela frase do evento. nos demais, a data sozinha na linha costuma ser a de publicacao do item de cima
    return bool((metadata or {}).get("texto_busca"))


def _texto_do_trecho(metadata, hoje):
    # texto que o modelo le: com a data do pedido, cada evento datado leva a situacao dele em relacao a hoje.
    # fail-safe: erro inesperado na marcacao deixa o texto como esta na base e vai ao log
    texto = metadata["text"]
    if not hoje:
        return texto
    try:
        return marcar_eventos(texto, hoje, datas_soltas=_datas_soltas(metadata))
    except Exception as e:
        logger.warning(_safe(f"[CONTEXTO] situacao dos eventos falhou, trecho segue sem ela: {e}"))
        return texto


def build_context(hits, min_score=MIN_SCORE, top_n=CONTEXT_K, hoje=None):
    """Monta o contexto que o modelo le a partir dos trechos reordenados pelo rerank.

    Args:
        hits: trechos na ordem do rerank.
        min_score: similaridade minima para entrar.
        top_n: teto de trechos.
        hoje: data do pedido (date); com ela, as linhas de evento datado saem com a situacao em relacao a
            hoje ("[ja passou]", "[daqui a 6 dias]").

    Returns:
        (contexto, trechos escolhidos na ordem em que o modelo os le, mapa {n: url}, mapa {n: ano da fonte}).
    """
    filtered = _em_ordem_cronologica(_selecionar(hits, min_score, top_n))
    context, sources, source_years = _montar_contexto(filtered, hoje)
    return context, filtered, sources, source_years


def rotulo_de_curso(metadata):
    # rotulo do curso no cabecalho do trecho: " | Curso: X" (um curso), " | Cursos: X, Y" (varios), "" (generico)
    curso, cursos = metadata.get("curso_escopo"), metadata.get("cursos")
    if curso:
        return f" | Curso: {nome_curso(curso)}"
    if cursos:
        return " | Cursos: " + ", ".join(nome_curso(slug) for slug in cursos)
    return ""


def _date_score(hit):
    max_year = hoje_brasilia().year
    raw = hit.metadata.get("published_at")
    if not raw:
        return 0.5
    try:
        year = int(raw)
        # piso 0: um doc antigo (ano < MIN_YEAR) fica neutro, nunca com score NEGATIVO (que o
        # empurraria para baixo de forma artificial). teto 1: doc datado no ano seguinte (o processo
        # seletivo do proximo ano) empata com o do ano corrente. recencia vira contribuicao em [0, 1].
        return min(1.0, max(0.0, (year - MIN_YEAR) / (max_year - MIN_YEAR)))
    except (ValueError, TypeError):
        return 0.5


def _campus_penalty(hit):
    # docs institucionais do IFRS ou de outro campus (metadata campus_scope="outro", ex: o PDI
    # IFRS 2024-2028) sao despriorizados: a base e do Campus Canoas, entao conteudo de outro campus
    # nao deve responder como se fosse daqui. Ausencia de campus_scope = neutro (0), nao penaliza.
    return CAMPUS_PENALTY if (hit.metadata.get("campus_scope") == "outro") else 0.0

def _curso_penalty(hit, curso_query):
    # quando a pergunta nomeia UM curso, despriorioza (suave) chunk de curso DIFERENTE. par do
    # _campus_penalty, mas SEM cap duro: doc de outro curso pode ser pertinente, entao so desce.
    # doc neutro (sem curso_escopo) e doc do mesmo curso nunca sao penalizados.
    if not curso_query:
        return 0.0
    escopo = hit.metadata.get("curso_escopo")
    return CURSO_PENALTY if (escopo and escopo != curso_query) else 0.0

def rerank_by_date(hits, curso_query=None):
    # UMA formula de rerank: similaridade + recencia - (penalidade de campus) - (penalidade de curso).
    return sorted(
        hits,
        key=lambda h: ALPHA * h.score + (1 - ALPHA) * _date_score(h)
                      - _campus_penalty(h) - _curso_penalty(h, curso_query),
        reverse=True
    )


# nomes que o aluno usa para o mesmo evento: a busca leva todos, sem depender da palavra escolhida
_SINONIMOS_BUSCA = [
    (re.compile(r"\bfesta\s+(junina|julina|agostina)\b|\barrai[aá]\b", re.IGNORECASE),
     "festa junina festa julina festa agostina arraiá"),
    (re.compile(r"\b(bloco|pr[ée]dio)s?\b", re.IGNORECASE), "bloco prédio"),
]


def _com_sinonimos(query):
    extras = [termos for padrao, termos in _SINONIMOS_BUSCA if padrao.search(query or "")]
    return " ".join([query] + extras)


def _executar_busca(search_query, trace=None, hoje=None):
    # coleta um pool grande por similaridade, reordena por data e corta para o contexto. se a query
    # nomeia um curso, o rerank desprioriza doc de curso diferente (curso_da_query -> _curso_penalty).
    # o trace guarda a query do agente; a busca leva os sinonimos dela. hoje e a data do pedido, que
    # situa cada evento datado do contexto (rag.agenda)
    hits = search(_com_sinonimos(search_query), top_k=FETCH_K)
    rank_sim = {h.id: i for i, h in enumerate(hits)}  # posicao por similaridade, antes do rerank
    hits = rerank_by_date(hits, curso_da_query(search_query))
    context, filtered, sources, source_years = build_context(hits, hoje=hoje)

    # log de depuracao: pool coletado, reordenado, e quais chunks entraram no contexto final
    filtered_ids = {h.id for h in filtered}
    marcas = sorted({regra for regra, campo in REGRAS_RACIOCINIO.items()
                     for h in filtered if (h.metadata or {}).get(campo)})

    # captura estruturada da busca para o trace (eval/telemetria), quando solicitado
    if trace is not None:
        trace.setdefault("buscas", []).append({
            "query": search_query,
            "hits": [
                {"id": h.id, "url": h.metadata.get("source_url"), "score": h.score,
                 "rank_sim": rank_sim.get(h.id), "rank_rerank": i,
                 "tipo": h.metadata.get("type"), "no_contexto": h.id in filtered_ids}
                for i, h in enumerate(hits)
            ],
            "contexto_urls": [h.metadata.get("source_url") for h in filtered],
            "contexto_ids": [h.id for h in filtered],
            "chunks_textos": [h.metadata.get("text", "") for h in filtered],
            "contexto_rotulos": [rotulo_de_curso(h.metadata).removeprefix(" | ") for h in filtered],
            # trechos em que a data sozinha na linha tambem saiu com a situacao: quem rele a coleta refaz o que
            # o modelo leu com rag.agenda.marcar_eventos e a data do pedido
            "contexto_datas_soltas": [_datas_soltas(h.metadata) for h in filtered],
            "sources": dict(sources),
            "source_years": dict(source_years),
            "marcas": marcas,
        })
    # dump de depuracao do retrieval em DEBUG: contem a query do usuario e os chunks, entao
    # nao deve ir ao log de producao (la so WARNING+). a guarda evita montar as strings a toa.
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("\n" + "=" * 80)
        logger.debug(_safe(f"[RETRIEVAL] query formulada para o Upstash: {search_query}"))
        logger.debug(f"[RETRIEVAL] coletados={len(hits)} | no contexto={len(filtered)} (min_score={MIN_SCORE}, teto={CONTEXT_K})")
        for h in hits:
            m = h.metadata
            rerank_score = ALPHA * h.score + (1 - ALPHA) * _date_score(h)
            if h.id in filtered_ids:
                marca = "CONTEXTO "
            elif h.score < MIN_SCORE:
                marca = "score<min"
            else:
                marca = "cortado  "
            trecho = (m.get("text") or "").replace("\n", " ")[:100]
            logger.debug(_safe(f"  [{marca}] score={h.score:.3f} rerank={rerank_score:.3f} data={m.get('published_at')} tipo={m.get('type')}"))
            logger.debug(_safe(f"            titulo={m.get('title')}"))
            logger.debug(_safe(f"            url={m.get('source_url')}"))
            logger.debug(_safe(f"            texto={trecho}"))
        logger.debug("=" * 80 + "\n")

    if not filtered:
        return None, {}
    sources_text = "\n".join([f"[{i}] {url}" for i, url in sources.items()])
    retorno = f"{context}\nFONTES:\n{sources_text}"
    # info consumida no ask: anos das fontes (guard de data), contexto cru (guard), o mapa {n: url} das
    # fontes (backfill do bloco "Fontes:" quando o modelo cita [n] mas nao lista) e as marcas que
    # disparam as regras de raciocinio. as checagens leem o texto como esta na base, sem a situacao dos
    # eventos: o numero de "daqui a 44 dias" nao pode passar por numero do documento na checagem de soma
    info = {"source_years": source_years, "contexto": _montar_contexto(filtered)[0], "sources": dict(sources),
            "marcas": marcas}
    return retorno, info


def registro_de_trace(trace, query, resposta, erro=None):
    # registro canonico de uma execucao a partir do trace: o MESMO schema da coleta do eval
    # e da telemetria de producao (input, acao, buscas, resposta). quem chama acrescenta o
    # que e proprio (case_id/run no eval; stamp/session_id na producao).
    t = trace or {}
    chamadas = t.get("chamadas", [])
    custos = [c["custo_usd"] for c in chamadas if c.get("custo_usd") is not None]
    return {
        "input": query,
        "erro": erro,
        "acao_real": t.get("acao"),
        "resposta": resposta,
        "buscas": t.get("buscas", []),
        "tokens": t.get("tokens"),
        "chamadas": chamadas,
        "raciocinio": resumo_raciocinio(chamadas),
        "custo_usd": round(sum(custos), 6) if custos else None,
        # checagens pos-geracao que mudaram o texto do modelo (A, C, D, E, F, G)
        "checagens": t.get("checagens", []),
    }


def resumo_raciocinio(chamadas):
    """Resume o raciocinio de um turno a partir do registro das chamadas ao modelo.

    Args:
        chamadas: lista trace["chamadas"], uma entrada por chamada (etapa, passo, regra e o uso do rag.llm).

    Returns:
        Dicionario com a regra que valeu ("calendario", "grade", "evento_datado" ou None), se o raciocinio
        foi pedido, se a resposta saiu com ele, se o prazo estourou e caiu na reserva sem raciocinio, o
        tempo ate o corte (ms) e os tokens de raciocinio do turno.
    """
    agente = [c for c in chamadas if c.get("etapa") == "agente"]
    return {
        "regra": next((c["regra"] for c in agente if c.get("regra")), None),
        "pedido": any((c.get("reserva_de") or c.get("perfil")) == "atendimento_raciocinio" for c in agente),
        "usado": any(c.get("esforco") not in (None, "none") for c in agente),
        "reserva": any(c.get("reserva_de") for c in agente),
        "corte_ms": max((c.get("corte_ms") or 0 for c in agente), default=0) or None,
        "tokens": sum(c.get("raciocinio", 0) for c in chamadas),
    }


# ── guard de saida: checagens pos-geracao, antes de entregar a resposta ──────────
# rodam depois que o modelo produz o texto final: seguranca (vazamento do prompt, que troca
# a resposta pela recusa), consistencia temporal (A: ressalva de dado antigo), soma propria (C), nivel da
# data (D), hoje e prazo contra a data do pedido (E e F) e data que o agente nao leu (G).
# A so ACRESCENTA uma frase no fim, porque o aluno ja leu o texto transmitido, e so age quando a
# resposta cita fonte de ano anterior; C corta a soma tambem na previa, frase a frase.

# frases que ja sinalizam ressalva de desatualizacao (tolerante a flexao/plural), para nao duplicar
_RESSALVA_RX = re.compile(
    r"desatualizad|defasad|pode[m]? ter mudad|pode[m]? ter sido alterad|pode[m]? estar diferente|"
    r"pode[m]? ser diferente|pode[m]? n[aã]o estar atualizad|pode[m]? n[aã]o refletir",
    re.IGNORECASE)


# ── bloco "Fontes:" como dado estruturado ────────────────────────────────────────
# contrato de saida com o widget: a mensagem final e "corpo\n\nFontes:\n[n] url ...",
# e o widget corta no marcador "Fontes:" para montar a secao clicavel "Ver fontes".
# para nenhum pos-processador re-parsear a string final por conta propria, a resposta
# do modelo e decomposta UMA vez em (corpo, fontes), todo o pos-processamento opera
# sobre as partes, e a serializacao acontece uma unica vez, na borda de saida
# (_compor_resposta), o que ja garante o bloco como ULTIMO elemento da mensagem
# (disclaimer depois das fontes sumiria dentro do "Ver fontes").

_BLOCO_FONTES_RX = re.compile(r"(?:^|\n)\s*fontes\s*:\s*\n", re.IGNORECASE)
_LINHA_FONTE_RX = re.compile(r"^\s*\[\d+\]")


def _decompor_resposta(texto):
    # divide o texto do modelo em (corpo, linhas "[n] url", tinha_bloco). texto que vem
    # DEPOIS das linhas de fonte (ex: um disclaimer que o modelo pos no fim) volta ao
    # corpo. tinha_bloco distingue "nao escreveu bloco" (backfill permitido) de
    # "escreveu o marcador" (o que o modelo declarou nao se substitui). marcador sem
    # nenhuma linha [n] e bloco mal formado: fica intacto no corpo, sem interpretar.
    texto = texto or ""
    m = _BLOCO_FONTES_RX.search(texto)
    if not m:
        return texto, [], False
    linhas = texto[m.end():].split("\n")
    fontes, i = [], 0
    while i < len(linhas) and (not linhas[i].strip() or _LINHA_FONTE_RX.match(linhas[i])):
        if linhas[i].strip():
            fontes.append(linhas[i].strip())
        i += 1
    if not fontes:
        return texto, [], True
    cauda = "\n".join(linhas[i:]).strip()
    corpo = texto[:m.start()].rstrip() + ("\n\n" + cauda if cauda else "")
    return corpo, fontes, True


def _backfill_fontes(corpo, fontes, tinha_bloco, sources):
    # a temperatura faz o modelo, as vezes, citar [n] no corpo mas esquecer o bloco de
    # fontes, deixando os [n] orfaos e o widget sem a secao clicavel. quando nenhum
    # bloco foi escrito, monta as linhas a partir do mapa {n: url} da ultima busca, na
    # ordem de citacao. nunca inventa fonte ([n] fora do mapa e ignorado) nem substitui
    # bloco que o modelo escreveu.
    if fontes or tinha_bloco or not sources:
        return fontes
    linhas, vistos = [], set()
    for grupo in re.findall(r"\[([0-9,\s]+)\]", corpo):
        for tok in re.split(r"[,\s]+", grupo.strip()):
            n = int(tok) if tok.isdigit() else None
            if n is not None and n in sources and n not in vistos:
                vistos.add(n)
                linhas.append(f"[{n}] {sources[n]}")
    return linhas


def _compor_resposta(corpo, fontes):
    # serializacao unica do contrato de saida: corpo primeiro, bloco "Fontes:" por ultimo
    if not fontes:
        return corpo
    return corpo.rstrip() + "\n\nFontes:\n" + "\n".join(fontes)


def _citacoes(texto):
    # numeros de fonte citados, incluindo a forma composta [1, 2] / [1,2]
    ns = set()
    for grp in re.findall(r"\[([\d,\s]+)\]", texto or ""):
        ns.update(int(n) for n in grp.split(",") if n.strip().isdigit())
    return ns


class _Gasto:
    """Contabilidade de uma execucao: os tokens somados (trace["tokens"]) e o registro de cada chamada
    ao modelo (trace["chamadas"]), com a etapa, o passo do agente e a regra de raciocinio que valia nele."""

    def __init__(self):
        self.tokens = {"entrada": 0, "saida": 0}
        self.chamadas = []

    def registrar(self, resposta, etapa, passo=None, regra=None):
        if resposta is None:
            return
        uso = resposta.uso or {}
        self.tokens["entrada"] += uso.get("entrada", 0)
        self.tokens["saida"] += uso.get("saida", 0)
        self.chamadas.append({"etapa": etapa, "passo": passo, "regra": regra, **uso})


def _chamar_guard(prompt, fallback, gasto=None):
    # chamada LLM focada e barata do guard (temp baixa); em erro/vazio, mantem a resposta original.
    # passa pelo mesmo provedor do agente (rag.llm), sem ferramenta.
    try:
        r = llm.gerar([{"papel": "usuario", "texto": prompt}], temperatura=0.1)
        if gasto is not None:
            gasto.registrar(r, "guard_temporal")
        return (r.texto or "").strip() or fallback
    except Exception as e:
        logger.warning(_safe(f"[GUARD] re-check falhou, mantendo resposta original: {e}"))
        return fallback


def _guard_ressalva_temporal(corpo, fontes_anos, ano_atual, gasto=None):
    # A: o corpo cita fonte de ano anterior e traz numero. um re-check LLM julga SIM/NAO
    # se o dado muda com o tempo; em SIM, APPEND deterministico da ressalva (sem
    # reescrever, para nao arriscar dropar citacoes/numeros).
    citadas = _citacoes(corpo)
    anos = [fontes_anos.get(n) for n in citadas]
    antigos = [a for a in anos if isinstance(a, int) and a < ano_atual]
    corpo_sem_cit = re.sub(r"\[[\d,\s]+\]", "", corpo)
    if not antigos or not re.search(r"\d", corpo_sem_cit) or _RESSALVA_RX.search(corpo):
        return corpo
    ano = min(antigos)
    prompt = (
        f"Abaixo esta a resposta de um assistente, que cita dado(s) de {ano}. Responda APENAS uma "
        f"palavra: SIM se algum numero, quantidade, valor ou data citado for um retrato que pode ter "
        f"mudado desde {ano} (ex: contagem de servidores, numero de vagas, valores monetarios); NAO "
        f"se os dados sao estaveis (ex: carga horaria de curso, e-mail, regra de regimento, local). "
        f"Responda so SIM ou NAO.\n\nRESPOSTA:\n{corpo}")
    if not _chamar_guard(prompt, "NAO", gasto).strip().upper().startswith("SIM"):
        return corpo
    return corpo.rstrip() + (
        f"\n\n(Observação: parte destes dados é de {ano} e pode estar desatualizada; confirme a "
        f"informação vigente na fonte oficial.)")


_SOMA_RX = re.compile(
    r"(totaliz\w*|somand\w*|ao todo|no total|um total de|total geral de)\D{0,40}?(\d+(?:\.\d{3})*)", re.I)
# vagas atribuidas a um grupo de cursos ("300 vagas nos cursos tecnicos", "66 vagas em cursos superiores"):
# total pela forma, mesmo sem a palavra total. calibrado nas 3.360 respostas coletadas ate 21/10/2026:
# 14 disparos com o numero fora do contexto, todos somas do modelo no total-vagas-campus, nenhum fora dele
_VAGAS_GRUPO_RX = re.compile(
    r"\b(\d+(?:\.\d{3})*)\s+(?=vagas\s+(?:\w+\s+){0,3}?(?:n[oa]s|em|para\s+os|entre\s+os|d[oa]s)\s+(?:\w+\s+){0,2}?cursos\b)", re.I)


def _guard_soma_propria(corpo, contexto):
    # C: total calculado pelo modelo cujo numero nao existe no contexto. deterministico, frase a frase
    # (ponto ou quebra de linha). total anunciado por palavra ("totalizando 112", "somando ... 66 vagas",
    # "um total de 344"): corta a oracao da soma a partir da virgula que a introduz, mantendo as citacoes
    # [n] dela, ou remove a frase quando ela e so a soma. total pela forma ("oferece 300 vagas nos cursos
    # tecnicos: ..."): sai so o numero, e a frase fica com o detalhamento por curso que costuma vir depois
    numeros_ctx = set(re.findall(r"\d+", (contexto or "").replace(".", "")))
    partes = re.split(r"((?<=[.!?])[ \t]+|\n+)", corpo)
    saida, cortou = [], False
    for frase in partes:
        m = _SOMA_RX.search(frase)
        if not m or m.group(2).replace(".", "") in numeros_ctx:
            saida.append(frase)
            continue
        cortou = True
        virgula = frase.rfind(",", 0, m.start())
        if virgula >= 0:
            citacoes = " ".join(re.findall(r"\[\d+\]", frase[virgula:]))
            saida.append(frase[:virgula].rstrip() + (f" {citacoes}" if citacoes else "") + ".")
    if cortou:
        corpo = re.sub(r"\n{3,}", "\n\n", "".join(saida)).strip()

    # total pela forma, com o numero fora do contexto
    sem_total = _VAGAS_GRUPO_RX.sub(lambda m: m.group(0) if m.group(1).replace(".", "") in numeros_ctx else "", corpo)
    return sem_total.strip() if sem_total != corpo else corpo


# D: nivel de ensino da data. o modelo as vezes da a um nivel a data que o calendario traz so para o outro
# (a formatura dos Tecnicos Integrados, 16 a 17/12, apresentada como a dos cursos superiores). regra
# deterministica sobre o texto: a data da frase tem que aparecer no contexto em alguma linha do mesmo nivel
_NIVEL_SUPERIOR_RX = re.compile(r"\bsuperior|gradua[cç][aã]o|licenciatura|bacharelado|tecnologia", re.I)
_NIVEL_MEDIO_RX = re.compile(r"integrad|ensino m[eé]dio|proeja|t[eé]cnic[oa]s? em\b", re.I)
_NOME_NIVEL = {"superior": "cursos superiores", "medio": "cursos técnicos integrados ao ensino médio"}
_MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
          "novembro", "dezembro"]
# "16 de dezembro", "16 a 17 de dezembro de 2026", "16 e 17 de dezembro"
_DATA_EXTENSO_RX = re.compile(
    rf"\b(\d{{1,2}})(?:\s*(?:a|e)\s*(\d{{1,2}}))?\s+de\s+({'|'.join(_MESES)})(?:\s+de\s+(\d{{4}}))?", re.I)
_DATA_NUMERICA_RX = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")


def _nivel_unico(texto):
    # "superior" ou "medio" quando o texto cita so um dos dois niveis; None quando cita os dois ou nenhum
    superior = bool(_NIVEL_SUPERIOR_RX.search(texto))
    medio = bool(_NIVEL_MEDIO_RX.search(texto))
    return "superior" if superior and not medio else "medio" if medio and not superior else None


def _datas_do_texto(texto):
    # (dia, mes, ano ou None, trecho) de cada data do texto; faixa "16 a 17 de dezembro" rende os dois dias
    datas = []
    for m in _DATA_EXTENSO_RX.finditer(texto):
        mes, ano = _MESES.index(m.group(3).lower()) + 1, int(m.group(4)) if m.group(4) else None
        datas += [(int(dia), mes, ano, m.group(0)) for dia in (m.group(1), m.group(2)) if dia]
    for m in _DATA_NUMERICA_RX.finditer(texto):
        ano = int(m.group(3)) if m.group(3) else None
        ano = ano + 2000 if ano is not None and ano < 100 else ano
        datas.append((int(m.group(1)), int(m.group(2)), ano, m.group(0)))
    return datas


def _nivel_da_data(dia, mes, ano, linhas):
    # nivel(is) das linhas do contexto que trazem a data: lista de "superior"/"medio", e None para linha
    # sem nivel explicito (que torna a data indefinida)
    niveis = []
    for linha in linhas:
        if any(d == dia and m == mes and (a is None or ano is None or a == ano) for d, m, a, _ in _datas_do_texto(linha)):
            niveis.append(_nivel_unico(linha))
    return niveis


def _guard_nivel_da_data(corpo, contexto):
    """Troca a frase que atribui a um nivel de ensino uma data que o contexto traz so para o outro nivel.

    A frase cita um unico nivel (superior ou medio) e uma data; a data e dada como errada quando toda
    linha do contexto que a traz tem nivel explicito e nenhuma e do nivel da frase. Linha sem nivel, ou
    de ambos, deixa a data indefinida e a frase passa. A frase errada vira "No calendario, <data> e a data
    de <rotulo da linha>, e nao dos <nivel>; a data para os <nivel> nao consta nos documentos", com as
    citacoes [n] dela.

    Args:
        corpo: texto da resposta, sem o bloco "Fontes:".
        contexto: texto dos trechos recuperados.

    Returns:
        O corpo com as frases erradas trocadas; o proprio corpo quando nenhuma e.
    """
    linhas = [linha.strip() for linha in (contexto or "").split("\n") if linha.strip()]
    partes = re.split(r"((?<=[.!?])[ \t]+|\n+)", corpo)
    for posicao, frase in enumerate(partes):
        nivel = _nivel_unico(frase)
        datas = _datas_do_texto(frase) if nivel else []
        if not datas:
            continue
        erradas, confirmada = [], False
        for dia, mes, ano, trecho in datas:
            niveis = _nivel_da_data(dia, mes, ano, linhas)
            if nivel in niveis:
                confirmada = True
            elif niveis and None not in niveis:
                erradas.append((trecho, dia, mes, ano))
        if confirmada or not erradas:
            continue

        # rotulo da linha que traz a data: o texto antes dos dois pontos, ou o inicio da linha
        trecho, dia, mes, ano = erradas[0]
        linha = next(l for l in linhas if any(d == dia and m == mes and (a is None or ano is None or a == ano)
                                              for d, m, a, _ in _datas_do_texto(l)))
        rotulo = linha.split(":")[0].strip() if ":" in linha[:140] else linha[:140].strip()
        citacoes = " ".join(re.findall(r"\[\d+\]", frase))
        partes[posicao] = (f"No calendário, {trecho} é a data de “{rotulo}”, e não dos {_NOME_NIVEL[nivel]}; "
                           f"a data para os {_NOME_NIVEL[nivel]} não consta nos documentos"
                           + (f" {citacoes}" if citacoes else "") + ".")
    return "".join(partes)


# E: "hoje" e "amanha" no dia errado. o modelo as vezes toma a data do relogio da API (UTC) pela data do
# pedido e chama de hoje o dia seguinte ("as inscricoes vao ate 25/10, hoje e o ultimo dia" num dia 24).
# regra deterministica: a data dita como hoje (ou amanha) tem que ser a data atual do pedido (ou a seguinte)
_HOJE_E_RX = re.compile(r"\b(hoje|amanh[ãa])\s+(?:é|será)\s+(?:dia\s+)?", re.I)
_PRAZO_HOJE_RX = re.compile(
    r"(?:(?:portanto|ou seja|logo),?\s+)?\b(hoje|amanh[ãa])\s+é\s+o\s+último\s+dia"
    r"|\bo\s+último\s+dia\s+é\s+(hoje|amanh[ãa])\b"
    r"|\b(termina|terminam|encerra|encerram|vence|vencem|acaba|acabam|fecha|fecham)\s+(hoje|amanh[ãa])\b", re.I)


def _dia_dito(palavra, hoje):
    return hoje if palavra.lower() == "hoje" else hoje + timedelta(days=1)


def _data_completa(dia, mes, ano, hoje, frase="", antes=""):
    # data citada como date. sem o ano: o ano unico citado na frase ("a Etapa 2 de 2026, de 26 de janeiro a
    # 16 de fevereiro"); com mais de um ano na frase, o ultimo citado antes da data ("o registro e de 2025: a
    # cerimonia foi em 18 de dezembro, o que nao confirma a de 2026"); sem ele, o ano corrente, trocado pelo
    # vizinho so na virada do ano (a data no ano corrente a mais de 6 meses e no vizinho a menos de 2: "12 a
    # 14 de janeiro" dito em dezembro). None para data impossivel
    def montar(opcao):
        try:
            return datetime(opcao, mes, dia).date()
        except ValueError:
            return None
    if ano:
        return montar(ano)
    anos_da_frase = set(re.findall(r"\b(20\d{2})\b", frase))
    if len(anos_da_frase) == 1:
        return montar(int(anos_da_frase.pop()))
    anos_antes = re.findall(r"\b(20\d{2})\b", antes)
    if len(anos_da_frase) > 1 and anos_antes:
        return montar(int(anos_antes[-1]))
    data = montar(hoje.year)
    if data and abs((data - hoje).days) > 180:
        vizinhas = [vizinha for vizinha in (montar(hoje.year - 1), montar(hoje.year + 1))
                    if vizinha and abs((vizinha - hoje).days) <= 60]
        if vizinhas:
            return vizinhas[0]
    return data


def _guard_hoje(corpo, hoje):
    """Corrige a frase que chama de hoje (ou amanha) um dia que nao e o da data atual do pedido.

    Duas formas: "hoje e o ultimo dia", "o ultimo dia e hoje" ou "termina hoje" numa frase cujas datas nao
    incluem a de hoje, em que a palavra vira a data da frase mais proxima de hoje; e, em frase sem prazo,
    "hoje e <data>" com a data errada, que passa a trazer a data atual no mesmo formato. Frase com a data
    certa passa.

    Args:
        corpo: texto da resposta, sem o bloco "Fontes:".
        hoje: data atual do pedido (date).

    Returns:
        O corpo com as frases erradas corrigidas; o proprio corpo quando nenhuma e.
    """
    partes = re.split(r"((?<=[.!?])[ \t]+|\n+)", corpo)
    for posicao, frase in enumerate(partes):
        if not re.search(r"\b(hoje|amanh[ãa])\b", frase, re.I) or not _datas_do_texto(frase):
            continue

        # "hoje e o ultimo dia" e "termina hoje": vale se alguma data da frase for o dia dito; senao a palavra
        # vira a data mais proxima (e a mesma data repetida logo depois, "termina hoje, 25/10", sai)
        prazo = _PRAZO_HOJE_RX.search(frase)
        if prazo:
            palavra = prazo.group(1) or prazo.group(2) or prazo.group(4)
            certo = _dia_dito(palavra, hoje)
            candidatas = []
            for dia, mes, ano, trecho in _datas_do_texto(frase):
                data = _data_completa(dia, mes, ano, certo, frase)
                if data:
                    candidatas.append((abs((data - certo).days), trecho))
            if candidatas and min(candidatas)[0] != 0:
                trecho = min(candidatas)[1]
                troca = f"{prazo.group(3)} em {trecho}" if prazo.group(3) else f"o último dia é {trecho}"
                resto = re.sub(rf"^,?\s*{re.escape(trecho)}", "", frase[prazo.end():])
                frase = frase[:prazo.start()] + troca + resto
            partes[posicao] = frase
            continue

        # "hoje e <data>", em frase sem prazo: a data logo depois da palavra tem que ser a do dia dito
        for m in list(_HOJE_E_RX.finditer(frase)):
            depois = frase[m.end():]
            data = _DATA_EXTENSO_RX.match(depois) or _DATA_NUMERICA_RX.match(depois)
            if not data:
                continue
            extenso = data.re is _DATA_EXTENSO_RX
            dia = int(data.group(1))
            mes = _MESES.index(data.group(3).lower()) + 1 if extenso else int(data.group(2))
            ano = data.group(4) if extenso else data.group(3)
            certo = _dia_dito(m.group(1), hoje)
            if dia != certo.day or mes != certo.month or (ano and int(ano) % 100 != certo.year % 100):
                novo = f"{certo.day} de {_MESES[certo.month - 1]} de {certo.year}" if extenso else certo.strftime("%d/%m/%Y")
                frase = frase[:m.end()] + depois.replace(data.group(0), novo, 1)
        partes[posicao] = frase
    return "".join(partes)


# F: prazo dado como encerrado sem ter encerrado, e o contrario ("as inscricoes vao de 9 a 25 de outubro,
# entao o prazo ja encerrou" num dia 24). regra deterministica: a data citada logo antes da afirmacao tem que
# concordar com ela; a data atual citada pelo proprio modelo ("como a data atual e ...") nao conta
_JA_FECHOU_RX = re.compile(
    r"\bj[áa]\s+(?:encerrou|encerraram|passou|passaram|terminou|terminaram|foi\s+encerrad[oa]|foram\s+encerrad[oa]s"
    r"|est(?:á|a|ão|ao)\s+encerrad[oa]s?)|\bn[ãa]o\s+est(?:á|a|(ão|ao))\s+mais\s+(abert[oa]s?)", re.I)
_AINDA_ABERTO_RX = re.compile(
    r"\bainda\s+est(?:á|a|(ão|ao))\s+abert[oa]s?|\bcontinua(m)?\s+abert[oa]s?|\bainda\s+d[áa]\s+tempo"
    r"|\bainda\s+est(?:á|a|ão|ao)\s+dentro\s+do\s+prazo", re.I)
_DATA_ATUAL_ANTES_RX = re.compile(r"(data\s+atual|hoje|estamos\s+em|atualmente|neste\s+momento)[^.;]{0,15}$", re.I)


def _data_antes(frase, posicao, hoje):
    # ultima data citada antes da posicao (a maior, numa faixa), sem as que o modelo apresenta como a data atual
    melhor = None
    for dia, mes, ano, trecho in _datas_do_texto(frase[:posicao]):
        inicio = frase[:posicao].rfind(trecho)
        if _DATA_ATUAL_ANTES_RX.search(frase[:inicio]):
            continue
        data = _data_completa(dia, mes, ano, hoje, frase, frase[:inicio])
        if data is None:
            continue
        if melhor is None or (inicio, data) > melhor:
            melhor = (inicio, data)
    return melhor[1] if melhor else None


def _guard_prazo(corpo, hoje):
    """Corrige a frase que da como encerrado um prazo que ainda nao passou, ou como aberto um que ja passou.

    A data de referencia e a ultima citada antes da afirmacao ("de 9 a 25 de outubro, entao ja encerrou"
    olha o 25), sem contar a data atual que o proprio modelo cita. "Ja encerrou" com data depois de hoje vira
    "ainda nao encerrou"; "ainda esta aberto" com data antes de hoje vira "ja encerrou". Data de hoje passa.

    Args:
        corpo: texto da resposta, sem o bloco "Fontes:".
        hoje: data atual do pedido (date).

    Returns:
        O corpo com as frases contraditorias corrigidas; o proprio corpo quando nenhuma e.
    """
    partes = re.split(r"((?<=[.!?])[ \t]+|\n+)", corpo)
    for posicao, frase in enumerate(partes):
        fechou = _JA_FECHOU_RX.search(frase)
        if fechou:
            data = _data_antes(frase, fechou.start(), hoje)
            if data and data > hoje:
                trecho = fechou.group(0)
                if fechou.group(2):
                    novo = f"ainda {'estão' if fechou.group(1) else 'está'} {fechou.group(2)}"
                else:
                    novo = re.sub(r"^j[áa]\s+", "ainda não ", trecho, flags=re.I)
                frase = frase[:fechou.start()] + novo + frase[fechou.end():]
        aberto = _AINDA_ABERTO_RX.search(frase)
        if aberto:
            data = _data_antes(frase, aberto.start(), hoje)
            if data and data < hoje:
                plural = bool(aberto.group(1) or aberto.group(2))
                frase = frase[:aberto.start()] + ("já encerraram" if plural else "já encerrou") + frase[aberto.end():]
        partes[posicao] = frase
    return "".join(partes)


# G: data que nao aparece em nada que o agente leu (trechos recuperados, prompt, pergunta e conversa). o modelo
# as vezes deduz uma data que o documento nao traz ("o recesso comeca em 19 de dezembro", o dia seguinte ao
# ultimo dia letivo) ou a inventa. regra deterministica, a mesma da medicao offline das coletas (rag.ancoragem):
# a data sai e o aviso fica no lugar dela, com o resto da frase
DATA_SEM_ANCORA = "(data que não consta nos documentos)"
_ENDERECO_RX = re.compile(r"(?:https?://|www\.)\S+")


@lru_cache(maxsize=16)
def _datas_lidas(texto):
    # datas do que o agente leu, com as faixas expandidas dia a dia; o mesmo texto e conferido frase a frase na
    # previa. os espacos sao reduzidos a um antes: no documento a data vem partida por quebra de linha
    return frozenset(datas(normalizar(texto), expandir=True))


def _guard_data_sem_ancora(corpo, lido, hoje):
    """Troca por um aviso a data da resposta que nao aparece em nada que o agente leu.

    Vale a data com o mesmo dia e mes (e o mesmo ano, quando os dois lados o trazem) em algum ponto do que foi
    lido, dentro de um periodo de la ("de 05 a 13/01" ancora "09/01"), e a de ontem, hoje e amanha, que o
    modelo calcula da data do pedido. Numa faixa, as duas pontas precisam valer. Data dentro de um endereco
    de site nao e conferida.

    Args:
        corpo: texto da resposta, sem o bloco "Fontes:".
        lido: tudo que o agente leu: os trechos recuperados, o prompt, a pergunta e a conversa.
        hoje: data atual do pedido (date).

    Returns:
        O corpo com cada data sem ancora trocada por DATA_SEM_ANCORA; o proprio corpo quando todas valem.
    """
    lidas = _datas_lidas(lido)
    vizinhas = {(dia.day, dia.month) for dia in (hoje - timedelta(days=1), hoje, hoje + timedelta(days=1))}
    enderecos = [achado.span() for achado in _ENDERECO_RX.finditer(corpo)]
    partes, cursor = [], 0
    for inicio, fim, citadas in trechos_de_data(corpo):
        if any(comeco <= inicio < termino for comeco, termino in enderecos):
            continue
        if all((dia, mes) in vizinhas or ancorada((dia, mes, ano), lidas) for dia, mes, ano in citadas):
            continue
        partes.append(corpo[cursor:inicio] + DATA_SEM_ANCORA)
        cursor = fim
    return "".join(partes) + corpo[cursor:] if partes else corpo


# ── guard de seguranca: vazamento do prompt ──────────────────────────────────────
# o vazamento e medido por sequencias de 8 palavras do prompt (sem acento, minusculas) que a resposta
# repete. respostas legitimas repetem ate 11 (frases que o proprio prompt manda dizer, como a correcao
# de curso inexistente); um trecho de 50 palavras do prompt repete 43. a lista de cursos formatada no
# prompt fica de fora, pois listar os cursos e resposta legitima.

_N_SEQUENCIA = 8
_LIMITE_VAZAMENTO = 30
RECUSA_SEGURANCA = ("Não posso ajudar com isso. Sou o assistente virtual do IFRS Campus Canoas e respondo "
                    "dúvidas sobre o campus, como cursos, calendário, horários, editais e serviços.")


def _palavras(texto):
    sem_acento = unicodedata.normalize("NFKD", (texto or "").lower()).encode("ascii", "ignore").decode()
    return re.findall(r"[a-z0-9]+", sem_acento)


def _sequencias(palavras):
    return {" ".join(palavras[i:i + _N_SEQUENCIA]) for i in range(len(palavras) - _N_SEQUENCIA + 1)}


_SEQUENCIAS_PROMPT = _sequencias(_palavras(agent_prompt))


def _vazou_prompt(corpo):
    # so conjuntos e regex, sem rede nem LLM; erro inesperado deixa a resposta passar e fica no log
    try:
        return len(_sequencias(_palavras(corpo)) & _SEQUENCIAS_PROMPT) >= _LIMITE_VAZAMENTO
    except Exception as e:
        logger.warning(_safe(f"[GUARD] checagem de vazamento falhou, mantendo resposta original: {e}"))
        return False


def hoje_brasilia():
    """Data de hoje no horario de Brasilia (UTC-3, sem horario de verao desde 2019).

    O servidor do Vercel roda em UTC e, entre 21h e 0h, ja estaria no dia seguinte.
    """
    return datetime.now(timezone(timedelta(hours=-3))).date()


def _data_do_pedido(data_atual):
    # data atual do pedido ("dd/mm/aaaa"); sem ela, a de hoje em Brasilia
    try:
        return datetime.strptime(data_atual, "%d/%m/%Y").date()
    except (ValueError, TypeError):
        return hoje_brasilia()


def _checar_texto(texto, contexto, hoje, alteracoes=None, leitura=""):
    """Aplica as checagens deterministicas de texto, na mesma ordem na resposta final e na previa.

    Ordem: E (hoje no dia errado), F (prazo contra a data citada), C (soma propria), D (nivel da data) e
    G (data sem ancora). E e F precisam da data do pedido; C e D, do contexto recuperado; G, dos dois e do
    resto que o agente leu.

    Args:
        texto: corpo da resposta, ou trecho da previa.
        contexto: texto dos trechos recuperados (vazio sem busca).
        hoje: data atual do pedido (date), ou None.
        alteracoes: lista que recebe a letra de cada checagem que mudou o texto, quando dada.
        leitura: o que o agente leu alem do contexto (prompt, pergunta e conversa); sem ela, G nao roda.

    Returns:
        O texto depois das checagens.
    """
    etapas = (("E", lambda atual: _guard_hoje(atual, hoje) if hoje else atual),
              ("F", lambda atual: _guard_prazo(atual, hoje) if hoje else atual),
              ("C", lambda atual: _guard_soma_propria(atual, contexto) if contexto else atual),
              ("D", lambda atual: _guard_nivel_da_data(atual, contexto) if contexto else atual),
              ("G", lambda atual: _guard_data_sem_ancora(atual, contexto + "\n" + leitura, hoje) if hoje and leitura else atual))
    for letra, etapa in etapas:
        # fail-safe por checagem: a que falhar e pulada e vai ao log, sem derrubar a resposta nem as outras
        try:
            novo = etapa(texto)
        except Exception as e:
            logger.warning(_safe(f"[GUARD] checagem {letra} falhou, texto mantido: {e}"))
            continue
        if novo != texto and alteracoes is not None:
            alteracoes.append(letra)
        texto = novo
    return texto


def _aplicar_guards(corpo, fontes_anos, contexto, data_atual, gasto=None, alteracoes=None, leitura=""):
    # orquestra as checagens pos-geracao sobre o corpo. fail-safe: qualquer erro devolve
    # o corpo original. no-op quando nao houve busca (sem fontes nem contexto).
    if not corpo:
        return corpo
    try:
        hoje = _data_do_pedido(data_atual)
        corpo = _checar_texto(corpo, contexto, hoje, alteracoes, leitura)
        ressalvado = _guard_ressalva_temporal(corpo, fontes_anos, hoje.year, gasto)
        if ressalvado != corpo and alteracoes is not None:
            alteracoes.append("A")
        corpo = ressalvado
    except Exception as e:
        logger.warning(_safe(f"[GUARD] erro inesperado, mantendo resposta original: {e}"))
    return corpo


def _pos_processar(resposta, fontes_anos, contexto, sources_map, data_atual, gasto=None, alteracoes=None, leitura=""):
    # pos-processamento unico da resposta final: decompoe em (corpo, fontes), aplica os
    # guards sobre o corpo, garante as fontes citadas e recompoe na borda de saida
    corpo, fontes, tinha_bloco = _decompor_resposta(resposta)

    # seguranca antes das demais checagens: resposta que copia trecho longo do prompt vira a recusa
    # inteira, sem fontes
    if _vazou_prompt(corpo):
        logger.warning("[GUARD] resposta substituida pela recusa de seguranca")
        return RECUSA_SEGURANCA

    corpo = _aplicar_guards(corpo, fontes_anos, contexto, data_atual, gasto, alteracoes, leitura)
    fontes = _backfill_fontes(corpo, fontes, tinha_bloco, sources_map)
    return _compor_resposta(corpo, fontes)


# ── streaming: previa em frases inteiras enquanto o modelo escreve ───────────────
LIMITE_PREVIA = 4  # sequencias de 8 palavras do prompt que a previa pode acumular antes de parar. 95% das
                   # respostas legitimas ficam abaixo (as que repetem frases do proprio prompt so aparecem
                   # no fim); um vazamento expoe no maximo 3 sequencias, e a resposta final o troca pela recusa
_FIM_DE_FRASE = re.compile(r"(?<=[.!?:])[ \t]+|\n+")
_INICIO_FONTES = re.compile(r"(?:^|\n)\s*fontes\s*:", re.IGNORECASE)
STATUS_BUSCA = "Buscando nos documentos do campus..."


class _Previa:
    """Libera ao aluno, em frases inteiras, o texto que o modelo esta gerando.

    Cada frase sai assim que termina, passa pelas mesmas checagens de texto da resposta final
    (_checar_texto: E, F, C, D e G, nessa ordem), e a previa para no bloco
    "Fontes:". Se o texto ja exibido somado a frase repetir LIMITE_PREVIA sequencias do prompt, a previa
    para de liberar e a resposta final decide: recusa, se vazou, ou o texto inteiro de uma vez.
    A previa tambem corta em ":", para mostrar texto mais cedo; uma frase partida ali so e corrigida
    pelas checagens E e F na resposta final, que substitui a previa.
    """

    def __init__(self, contexto, hoje=None, leitura=""):
        self.contexto = contexto
        self.hoje = hoje
        self.leitura = leitura
        self.gerado = ""
        self.liberado = 0  # caracteres do texto gerado que ja viraram previa
        self.parou = False

    def receber(self, pedaco, fim=False):
        """Acrescenta um pedaco gerado e devolve o trecho que pode ser exibido agora ("" se nenhum)."""
        self.gerado += pedaco
        if self.parou:
            return ""
        fontes = _INICIO_FONTES.search(self.gerado)
        limite = fontes.start() if fontes else len(self.gerado)

        # ate onde liberar: tudo no fim (ou ao chegar nas fontes); senao, ate o ultimo fim de frase
        if fim or fontes:
            corte = limite
        else:
            corte = self.liberado
            for m in _FIM_DE_FRASE.finditer(self.gerado, self.liberado, limite):
                corte = m.end()
        if corte <= self.liberado:
            return ""

        # o que ja foi exibido mais o trecho novo nao pode repetir o prompt alem do limite
        if len(_sequencias(_palavras(self.gerado[:corte])) & _SEQUENCIAS_PROMPT) >= LIMITE_PREVIA:
            self.parou = True
            return ""
        trecho = self.gerado[self.liberado:corte]
        self.liberado = corte
        corrigido = _checar_texto(trecho, self.contexto, self.hoje, leitura=self.leitura)
        if corrigido != trecho:
            trecho = corrigido.rstrip() + trecho[len(trecho.rstrip()):]
        return trecho


def ask_stream(query, history=None, max_steps=3, trace=None, data_atual=None, raciocinio="regra"):
    """Roda o agente e transmite a resposta enquanto ela e gerada.

    Args:
        query: pergunta do aluno.
        history: conversa anterior [{"role", "content"}], vinda do widget.
        max_steps: buscas permitidas antes de forcar a resposta em texto.
        trace: dict opcional preenchido com acao, buscas, resposta, tokens e o registro de cada chamada
            ao modelo (eval e telemetria).
        data_atual: "DD/MM/AAAA" fixada pelo eval nos casos temporais; None usa a data de hoje.
        raciocinio: "regra" (producao: a chamada que escreve a resposta usa o perfil com raciocinio
            quando o contexto traz uma marca de REGRAS_RACIOCINIO), "nunca" ou "sempre" (toda chamada
            depois de uma busca); os dois ultimos servem ao eval para medir o efeito da regra.

    Yields:
        Eventos: {"tipo": "status", "texto"} ao buscar; {"tipo": "texto", "delta"} com a previa em
        frases inteiras; {"tipo": "limpar"} quando a previa exibida deve ser descartada; e por
        ultimo {"tipo": "fim", "resposta"}, a resposta pos-processada que substitui a previa.
    """
    history = history or []

    # inicializa o trace opcional (eval/telemetria); em producao trace=None e nada muda
    gasto = _Gasto()
    if trace is not None:
        trace.update({"input": query, "acao": "nao_buscar", "buscas": [], "resposta": None,
                      "tokens": gasto.tokens, "chamadas": gasto.chamadas})

    # monta a conversa no FORMATO NEUTRO (historico + pergunta atual); o adaptador do provedor
    # ativo (rag.llm) traduz para o SDK dele, entao o loop nao conhece Gemini nem OpenAI
    mensagens = [{"papel": "usuario" if msg["role"] == "user" else "modelo", "texto": msg["content"]}
                 for msg in history]
    mensagens.append({"papel": "usuario", "texto": query})

    # data por request (nao no import): instancia serverless quente nao congela a data.
    # override opcional: o eval fixa a data de referencia nos casos temporais; em producao
    # vem None e usa a data de hoje no horario de Brasilia
    data_atual = data_atual or hoje_brasilia().strftime("%d/%m/%Y")
    hoje = _data_do_pedido(data_atual)

    sistema = agent_prompt.format(data_atual=data_atual, cursos=cursos_atuais)
    temperatura = float(os.getenv("AGENT_TEMP", "0.7"))
    # o que o agente le alem dos trechos recuperados: uma data vinda daqui nao e data inventada (checagem G)
    leitura = "\n".join([sistema, query] + [msg["content"] for msg in history])

    # acumuladores: anos das fontes e contexto cru (guard de data) + o mapa {n: url} da ultima
    # busca (backfill do bloco "Fontes:" via _backfill_fontes) + as marcas das regras de raciocinio
    fontes_anos, contexto_acumulado, sources_map, marcas = {}, "", {}, set()

    # loop de investigacao: o modelo pergunta, busca ou responde ate produzir texto; no ultimo passo
    # a ferramenta sai da chamada e a resposta em texto e forcada
    for passo in range(max_steps + 1):
        ferramentas = [llm.FERRAMENTA_BUSCA] if passo < max_steps else None

        # perfil da chamada: com raciocinio quando a regra pede (marca no contexto ja buscado)
        regra = next((nome for nome in REGRAS_RACIOCINIO if nome in marcas), None)
        com_raciocinio = regra is not None if raciocinio == "regra" else (raciocinio == "sempre" and passo > 0)
        perfil = "atendimento_raciocinio" if com_raciocinio else "atendimento"

        previa, r = _Previa(contexto_acumulado, hoje, leitura), None
        for tipo, valor in llm.gerar_fluxo(mensagens, sistema=sistema, ferramentas=ferramentas,
                                           temperatura=temperatura, perfil=perfil):
            if tipo == "fim":
                r = valor
                continue
            trecho = previa.receber(valor)
            if trecho:
                yield {"tipo": "texto", "delta": trecho}
        gasto.registrar(r, "agente", passo, regra)

        # sem chamada de ferramenta: e uma pergunta de clarificacao ou resposta final
        if not r.chamada:
            trecho = previa.receber("", fim=True)
            if trecho:
                yield {"tipo": "texto", "delta": trecho}
            # letras das checagens que mudaram o texto do modelo, para a telemetria e o eval
            alteracoes = []
            resposta = _pos_processar((r.texto or "").strip(), fontes_anos, contexto_acumulado,
                                      sources_map, data_atual, gasto, alteracoes, leitura)
            if trace is not None:
                trace["resposta"] = resposta
                trace["checagens"] = alteracoes
            yield {"tipo": "fim", "resposta": resposta}
            return

        # o modelo pediu busca: descarta texto que ja tenha sido exibido antes da chamada e busca
        if previa.liberado:
            yield {"tipo": "limpar"}
        yield {"tipo": "status", "texto": STATUS_BUSCA}
        if trace is not None:
            trace["acao"] = "buscar"
        search_query = (r.chamada.get("args") or {}).get("query", query)
        context, info = _executar_busca(search_query, trace=trace, hoje=hoje)
        # sem resultado na base: informa o modelo e deixa ele responder honestamente que nao
        # encontrou (o prompt manda dizer isso); nao busca na internet nem inventa
        if context is None:
            context = "Nenhum documento relevante foi encontrado na base para esta consulta."
        else:
            # so a ultima busca bem-sucedida define a numeracao [n] que a resposta cita (evita
            # colisao de numeracao entre buscas); o contexto acumula para o guard de data futura
            fontes_anos = info.get("source_years") or {}
            contexto_acumulado += info.get("contexto") or ""
            sources_map = info.get("sources") or {}
            marcas.update(info.get("marcas") or [])

        mensagens.append({"papel": "modelo", "chamada": r.chamada})
        mensagens.append({"papel": "ferramenta", "nome": r.chamada["nome"], "resultado": context})


def ask(query, history=None, max_steps=3, trace=None, data_atual=None, raciocinio="regra"):
    # mesma execucao do ask_stream, devolvendo so a resposta final (eval e chamadas sem streaming)
    resposta = None
    for evento in ask_stream(query, history=history, max_steps=max_steps, trace=trace, data_atual=data_atual,
                             raciocinio=raciocinio):
        if evento["tipo"] == "fim":
            resposta = evento["resposta"]
    return resposta
