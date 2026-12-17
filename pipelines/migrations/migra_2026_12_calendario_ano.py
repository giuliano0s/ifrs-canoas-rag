"""Migração 2026-12: linhas de ano errado do calendário acadêmico trocadas pela releitura conferida.

A conferência de datas da ingestão (`confere_calendario`, em pipelines/parser_pdf.py) comparava só o dia e o
mês da saída do estruturador com o texto do PDF. O calendário 2026 entrou na base com duas linhas de tabela
copiadas com o ano errado do próprio PDF: o 3º trimestre dos Integrados ao Ensino Médio começando em
08/09/2028 (o trecho caía num bloco "eventos de setembro de 2028") e as disciplinas de verão do Stricto Sensu
em 20/01/2025 a 06/02/2025 (bloco "janeiro de 2025"), linha herdada do calendário 2025. A conferência passou a
acusar data com ano fora do ano do calendário e do seguinte, e data cujo dia e mês o PDF traz só com outro ano.

Esta migração confere o texto estruturado de cada calendário da base (remontado dos trechos) contra o PDF
baixado. Cada acusado por ano errado é relido pelo pipeline (`parse_pdf`, até 3 leituras com a revisão de
ano), e do texto relido entram só as linhas que substituem as acusadas: a linha nova é a da releitura com o
mesmo dia e mês e o texto mais parecido, e a acusada sem par sai. As demais ficam como estão na base, porque a
releitura inteira reescreve as tabelas do fim, cujos rótulos de linha a extração perde (medido em 08/12/2026:
29 de 215 linhas, com "não haverá" trocado por "data a definir"). O plano só existe quando a releitura e o
texto corrigido saem sem data omitida, inventada nem de ano errado; o `source_hash` gravado é o do PDF, para a
ingestão diária não reprocessá-lo.

USO (nesta ordem; requer UPSTASH_WRITE_API_KEY, GEMINI_API_KEY_T1 e OPENAI_API_KEY):
  python -m pipelines.migrations.migra_2026_12_calendario_ano backup     # salva os trechos dos acusados, relê e monta o plano (sem escrita na base)
  python -m pipelines.migrations.migra_2026_12_calendario_ano aplicar    # insere os trechos do plano e só depois apaga os ids antigos que sobram
  python -m pipelines.migrations.migra_2026_12_calendario_ano verificar
  python -m pipelines.migrations.migra_2026_12_calendario_ano reverter   # volta os trechos salvos no backup
"""

import difflib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(RAIZ))
os.chdir(RAIZ)

from dotenv import load_dotenv

load_dotenv(RAIZ / ".env")

import fitz

from eval.run_eval import _casa_span, _norm
from pipelines.chunker import chunks_de_pdf
from pipelines.config import fetch, index
from pipelines.hashing import source_hash
from pipelines.ingest import ingest_chunks
from pipelines.parser_pdf import (CAMPOS_DE_DIVERGENCIA, _datas_estruturadas, calendario_divergente,
                                  confere_calendario, extract_calendar_text, parse_pdf, tabelas_do_calendario,
                                  texto_com_tabelas)
from rag import llm

BACKUP = RAIZ / "backups" / "migracao_2026_12_calendario_ano.json"
PLANO = RAIZ / "backups" / "migracao_2026_12_calendario_ano_plano.json"
APLICADA = RAIZ / "backups" / "migracao_2026_12_calendario_ano_aplicada.json"
GABARITOS = [RAIZ / "eval" / "golden_set.json", RAIZ / "eval" / "controle_set.json"]
PREFIXO_ANO = "ano do calend"
EXEMPLOS = 10
# semelhanca minima para a diferenca contar linha reescrita (conferida a olho nos pares do calendario 2026)
SEMELHANCA_MINIMA = 0.75


def _ordem(identificador):
    sufixo = identificador.rsplit("#", 1)[-1]
    return int(sufixo) if sufixo.isdigit() else 0


def _calendarios_na_base():
    """Trechos de calendario estruturado da base, sem vetor, agrupados por documento.

    Returns:
        Dict {url: [{"id", "metadata"}]} na ordem dos ids.
    """
    por_url, cursor = {}, ""
    while True:
        res = index.range(cursor=cursor, limit=1000, include_metadata=True)
        for vetor in res.vectors:
            meta = vetor.metadata or {}
            if meta.get("type") == "pdf" and (meta.get("is_calendar") or (meta.get("text") or "").lower().startswith(PREFIXO_ANO)):
                por_url.setdefault(meta["source_url"], []).append({"id": vetor.id, "metadata": meta})
        cursor = res.next_cursor
        if cursor == "":
            break
    return {url: sorted(trechos, key=lambda trecho: _ordem(trecho["id"])) for url, trechos in por_url.items()}


def _texto_do_documento(trechos):
    """Texto estruturado do calendario remontado dos trechos: a linha do ano e um evento por linha.

    Args:
        trechos: trechos de um documento, na ordem dos ids.

    Returns:
        Texto no formato da saida do structure_calendar_text.
    """
    meta = trechos[0]["metadata"]
    if meta.get("texto_busca"):
        eventos = list(dict.fromkeys(trecho["metadata"]["texto_busca"].split(": ", 1)[1] for trecho in trechos))
        return f"Ano do calendário: {meta.get('published_at')}\n" + "\n".join(eventos)
    linhas = []
    for trecho in trechos:
        for linha in trecho["metadata"].get("text", "").split("\n"):
            if linha.strip() and linha.strip() not in linhas:
                linhas.append(linha.strip())
    return "\n".join(linhas)


def _baixar(url):
    resposta = fetch(url, timeout=60)
    resposta.raise_for_status()
    if not resposta.content.startswith(b"%PDF"):
        raise RuntimeError(f"resposta sem PDF: {url}")
    return resposta.content


def _cru(conteudo):
    with fitz.open(stream=conteudo, filetype="pdf") as documento:
        return texto_com_tabelas(extract_calendar_text(documento), tabelas_do_calendario(documento))


def _linhas_de_evento(texto):
    return [linha.strip() for linha in texto.split("\n") if linha.strip() and not linha.strip().lower().startswith(PREFIXO_ANO)]


def _contagem(conferencia):
    return {campo: len(getattr(conferencia, campo)) for campo in CAMPOS_DE_DIVERGENCIA}


def _linhas_de_ano_errado(cru, texto):
    # linhas de evento em que a conferencia acusa data de ano errado, conferidas uma a uma
    cabecalho = texto.split("\n", 1)[0]
    acusadas = []
    for linha in _linhas_de_evento(texto):
        conferida = confere_calendario(cru, f"{cabecalho}\n{linha}")
        if conferida.ano_fora or conferida.ano_divergente:
            acusadas.append(linha)
    return acusadas


def _diferenca(antigas, novas):
    """Compara as linhas de evento antigas e novas de um calendario.

    Args:
        antigas: linhas de evento do texto da base.
        novas: linhas de evento do texto novo.

    Returns:
        Dict com "iguais" (linhas), "mudaram" (pares antiga, nova com semelhanca de ao menos
        SEMELHANCA_MINIMA), "sumiram" e "apareceram".
    """

    # linha identica dos dois lados e igual; das demais, cada antiga pareia com a nova mais parecida
    conjunto_novas, conjunto_antigas = set(novas), set(antigas)
    iguais = [linha for linha in antigas if linha in conjunto_novas]
    sobra_nova = [linha for linha in novas if linha not in conjunto_antigas]
    mudaram, sumiram = [], []
    for linha in (linha for linha in antigas if linha not in conjunto_novas):
        parecidas = difflib.get_close_matches(linha, sobra_nova, n=1, cutoff=SEMELHANCA_MINIMA)
        if parecidas:
            mudaram.append((linha, parecidas[0]))
            sobra_nova.remove(parecidas[0])
        else:
            sumiram.append(linha)
    return {"iguais": iguais, "mudaram": mudaram, "sumiram": sumiram, "apareceram": sobra_nova}


def _corrigir_linhas(cru, texto_base, texto_relido):
    """Troca no texto da base so as linhas de ano errado, pela linha da releitura que traz o mesmo dia e mes.

    Args:
        cru: texto posicional do PDF.
        texto_base: texto estruturado da base.
        texto_relido: texto da releitura conferida.

    Returns:
        Par (texto corrigido, trocas): trocas e a lista de (linha acusada, linha nova ou None quando a
        linha sai), na ordem do documento.
    """
    linhas_base = set(_linhas_de_evento(texto_base))
    candidatas = [linha for linha in _linhas_de_evento(texto_relido) if linha not in linhas_base]
    acusadas = set(_linhas_de_ano_errado(cru, texto_base))
    cabecalho, *eventos = texto_base.split("\n")

    # cada acusada vira a candidata de mesmo dia e mes mais parecida com ela; sem candidata, sai
    corrigidas, trocas = [cabecalho], []
    for linha in eventos:
        if linha.strip() not in acusadas:
            corrigidas.append(linha)
            continue
        mesmas_datas = [nova for nova in candidatas if _datas_estruturadas(nova) == _datas_estruturadas(linha)]
        nova = max(mesmas_datas, key=lambda candidata: difflib.SequenceMatcher(None, linha, candidata).ratio(), default=None)
        trocas.append((linha.strip(), nova))
        if nova:
            corrigidas.append(nova)
            candidatas.remove(nova)
    return "\n".join(corrigidas), trocas


def _spans_de_gabarito(url):
    # (arquivo, caso, span) de todo caso do golden e do controle que lista a URL entre os gold_urls
    spans = []
    for arquivo in GABARITOS:
        for caso in json.loads(arquivo.read_text(encoding="utf-8"))["casos"]:
            if url in caso.get("gold_urls", []):
                spans += [(arquivo.name, caso["id"], span) for span in caso.get("answer_spans", [])]
    return spans


def _casa(span, textos):
    normalizados = [_norm(texto) for texto in dict.fromkeys(textos)]
    return _casa_span(span, " \n ".join(normalizados), normalizados)


def _com_custo(gerar_original, custos):
    # embrulha llm.gerar para somar o custo de cada chamada da releitura
    def gerar_com_custo(*args, **kwargs):
        resposta = gerar_original(*args, **kwargs)
        custos.append((resposta.uso or {}).get("custo_usd") or 0.0)
        return resposta
    return gerar_com_custo


def _plano_do_documento(url, acusado):
    """Rele o calendario pelo pipeline e monta os trechos com as linhas de ano errado corrigidas.

    Args:
        url: endereco do PDF.
        acusado: dict com os "trechos" da base, o "texto" remontado deles, o "cru" e o "conteudo" do PDF.

    Returns:
        Dict com o "resultado" do parse_pdf e, quando a releitura e o texto corrigido saem sem divergencia,
        o "texto" corrigido, as "trocas", a "conferencia" dele e os "trechos" novos.
    """
    conteudo, meta = acusado["conteudo"], acusado["trechos"][0]["metadata"]
    resultado = parse_pdf({"url": url, "size_kb": len(conteudo) // 1024, "parent": ""}, conteudo) or {}
    if not resultado.get("is_calendar") or calendario_divergente(resultado.get("calendar_check")):
        return {"resultado": resultado}

    # texto da base com as linhas acusadas trocadas; a conferencia dele contra o PDF tem que sair limpa
    texto, trocas = _corrigir_linhas(acusado["cru"], acusado["texto"], resultado["text"])
    conferencia = _contagem(confere_calendario(acusado["cru"], texto))
    if calendario_divergente(conferencia):
        return {"resultado": resultado, "texto": texto, "trocas": trocas, "conferencia": conferencia}
    pdf = {"source_url": url, "title": meta.get("title") or resultado.get("title", ""), "type": "pdf", "text": texto,
           "is_calendar": True, "source_hash": source_hash(conteudo), "published_at": meta.get("published_at")}
    trechos = chunks_de_pdf(pdf)
    for posicao, trecho in enumerate(trechos):
        trecho["id"] = f"{url}#{posicao}"
    return {"resultado": resultado, "texto": texto, "trocas": trocas, "conferencia": conferencia, "trechos": trechos}


def _imprimir_diferenca(titulo, diferenca, exemplos):
    print(f"  {titulo}: {len(diferenca['iguais'])} iguais, {len(diferenca['mudaram'])} mudaram, "
          f"{len(diferenca['sumiram'])} sumiram, {len(diferenca['apareceram'])} apareceram")
    for antes, depois in diferenca["mudaram"][:exemplos]:
        print(f"    mudou: {antes}\n        -> {depois}")
    for linha in diferenca["sumiram"][:exemplos]:
        print(f"    sumiu: {linha}")
    for linha in diferenca["apareceram"][:exemplos]:
        print(f"    apareceu: {linha}")


def _imprimir_plano(url, acusado, plano):
    """Imprime o plano de um calendario: conferencias, linhas trocadas, contagens, diferencas e gabaritos.

    Args:
        url: endereco do PDF.
        acusado: dict com os "trechos" da base, o "texto" remontado deles e a "conferencia" desse texto.
        plano: saida de _plano_do_documento com os trechos novos.

    Returns:
        Dict com o resumo do plano, para gravar junto dele.
    """
    print(f"\n== {url}")
    print(f"  texto da base: ano_fora {acusado['conferencia'].ano_fora} | ano_divergente {acusado['conferencia'].ano_divergente}")
    print(f"  releitura: {plano['resultado'].get('calendar_check')} | texto do plano: {plano['conferencia']}")
    print("  linhas de ano errado na base:")
    for linha, nova in plano["trocas"]:
        print(f"    - {linha}\n      -> {nova or 'removida'}")

    # trechos antes e depois, e as linhas de evento do plano e da releitura inteira contra as da base
    textos_antes = [trecho["metadata"].get("text", "") for trecho in acusado["trechos"]]
    textos_novos = [trecho["text"] for trecho in plano["trechos"]]
    print(f"  trechos: {len(textos_antes)} antes ({len(set(textos_antes))} blocos de mes), "
          f"{len(textos_novos)} depois ({len(set(textos_novos))} blocos de mes)")
    linhas_base = _linhas_de_evento(acusado["texto"])
    diferenca = _diferenca(linhas_base, _linhas_de_evento(plano["texto"]))
    diferenca_releitura = _diferenca(linhas_base, _linhas_de_evento(plano["resultado"]["text"]))
    _imprimir_diferenca("linhas de evento do plano", diferenca, EXEMPLOS)
    _imprimir_diferenca("releitura inteira, fora do plano", diferenca_releitura, 0)

    # cada span de gabarito que casava com um trecho antigo tem que casar com um trecho novo
    spans = [{"arquivo": arquivo, "caso": caso, "span": span, "antes": _casa(span, textos_antes),
              "depois": _casa(span, textos_novos)} for arquivo, caso, span in _spans_de_gabarito(url)]
    quebram = [item for item in spans if item["antes"] and not item["depois"]]
    print(f"  spans de gabarito com esta URL: {len(spans)}; casam antes {sum(item['antes'] for item in spans)}, "
          f"depois {sum(item['depois'] for item in spans)}; deixam de casar {len(quebram)}")
    for item in quebram:
        print(f"    QUEBRA {item['arquivo']} {item['caso']}: {item['span']}")
    return {"conferencia_releitura": plano["resultado"].get("calendar_check"), "conferencia": plano["conferencia"],
            "no_plano": True, "trocas": plano["trocas"], "trechos_antes": len(textos_antes),
            "trechos_depois": len(textos_novos), "diferenca": diferenca, "diferenca_releitura": diferenca_releitura,
            "texto_relido": plano["resultado"]["text"], "spans": spans}


def backup():
    if APLICADA.exists():
        sys.exit(f"migração já aplicada ({APLICADA}); o backup em {BACKUP} é o único jeito de revertê-la")
    if llm.PERFIS["ingestao"].provedor != "openai":
        sys.exit("o perfil de ingestao em rag/llm.py precisa ser da OpenAI: a releitura e feita com ele")

    # confere o texto de cada calendario da base contra o PDF; so o de ano errado vai para a releitura
    acusados = {}
    for url, trechos in _calendarios_na_base().items():
        conteudo = _baixar(url)
        cru = _cru(conteudo)
        texto = _texto_do_documento(trechos)
        conferencia = confere_calendario(cru, texto)
        print(f"  {url[-70:]}: {len(trechos)} trechos | omitidas {len(conferencia.omitidas)} inventadas "
              f"{len(conferencia.inventadas)} ano_fora {conferencia.ano_fora} ano_divergente {conferencia.ano_divergente}")
        if conferencia.ano_fora or conferencia.ano_divergente:
            acusados[url] = {"trechos": trechos, "conteudo": conteudo, "cru": cru, "texto": texto, "conferencia": conferencia}

    # backup com vetor e metadata de todos os trechos dos acusados
    salvos = {}
    for url, acusado in acusados.items():
        ids = [trecho["id"] for trecho in acusado["trechos"]]
        salvos[url] = []
        for inicio in range(0, len(ids), 100):
            salvos[url] += [{"id": vetor.id, "vector": list(vetor.vector), "metadata": vetor.metadata}
                            for vetor in index.fetch(ids=ids[inicio:inicio + 100], include_vectors=True,
                                                     include_metadata=True) if vetor]
    BACKUP.parent.mkdir(exist_ok=True)
    BACKUP.write_text(json.dumps(salvos, ensure_ascii=False), encoding="utf-8")
    print(f"backup: {sum(len(trechos) for trechos in salvos.values())} trechos de {len(salvos)} calendarios -> {BACKUP}")

    # releitura conferida de cada acusado; o plano so recebe o documento que sai sem divergencia nenhuma
    custos, gerar_original = [], llm.gerar
    llm.gerar = _com_custo(gerar_original, custos)
    trechos_do_plano, resumos = {}, {}
    try:
        for url, acusado in acusados.items():
            plano = _plano_do_documento(url, acusado)
            if "trechos" not in plano:
                print(f"\n== {url}\n  fica fora do plano: releitura {plano['resultado'].get('calendar_check')}, "
                      f"texto corrigido {plano.get('conferencia')}")
                resumos[url] = {"no_plano": False, "conferencia_releitura": plano["resultado"].get("calendar_check"),
                                "conferencia": plano.get("conferencia"), "texto_relido": plano["resultado"].get("text")}
                continue
            resumos[url] = _imprimir_plano(url, acusado, plano)
            trechos_do_plano[url] = plano["trechos"]
    finally:
        llm.gerar = gerar_original
    PLANO.write_text(json.dumps({"trechos": trechos_do_plano, "resumo": resumos}, ensure_ascii=False), encoding="utf-8")
    print(f"\nplano de {len(trechos_do_plano)} documentos -> {PLANO}")
    print(f"custo da releitura: US$ {sum(custos):.4f} em {len(custos)} chamadas ao modelo")


def aplicar():
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))["trechos"]

    # o documento nao pode ter mudado na base desde o backup
    atuais = _calendarios_na_base()
    for url in plano:
        if {trecho["id"] for trecho in atuais.get(url, [])} != {trecho["id"] for trecho in salvos[url]}:
            sys.exit(f"os trechos de {url} mudaram desde o backup; refaça o backup")

    # insere os novos antes de apagar o que sobrou do antigo (nunca apaga sem repor)
    novos = [trecho for trechos in plano.values() for trecho in trechos]
    ingest_chunks(novos)
    ids_novos = {trecho["id"] for trecho in novos}
    sobras = [trecho["id"] for url in plano for trecho in salvos[url] if trecho["id"] not in ids_novos]
    for inicio in range(0, len(sobras), 1000):
        index.delete(ids=sobras[inicio:inicio + 1000])
    APLICADA.write_text(json.dumps({"aplicada_em": datetime.now().isoformat(timespec="seconds"),
                                    "documentos": list(plano)}, ensure_ascii=False), encoding="utf-8")
    print(f"aplicado: {len(novos)} trechos em {len(plano)} documentos; {len(sobras)} ids antigos removidos")


def verificar():
    # os trechos do plano estao na base e o texto remontado deles passa na conferencia contra o PDF
    plano = json.loads(PLANO.read_text(encoding="utf-8"))["trechos"]
    atuais = _calendarios_na_base()
    for url, novos in plano.items():
        trechos = atuais.get(url, [])
        gravados = {trecho["id"]: trecho["metadata"] for trecho in trechos}
        iguais = sum(1 for trecho in novos if gravados.get(trecho["id"], {}).get("texto_busca") == trecho.get("texto_busca"))
        conferencia = _contagem(confere_calendario(_cru(_baixar(url)), _texto_do_documento(trechos))) if trechos else None
        print(f"  {url[-70:]}: {len(trechos)} trechos na base, {iguais}/{len(novos)} iguais ao plano | conferencia {conferencia}")


def reverter():
    # apaga os ids do plano e regrava os trechos do backup, sem campo nulo no metadata
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))["trechos"]
    ids_plano = [trecho["id"] for trechos in plano.values() for trecho in trechos]
    for inicio in range(0, len(ids_plano), 1000):
        index.delete(ids=ids_plano[inicio:inicio + 1000])
    vetores = [(trecho["id"], trecho["vector"], {chave: valor for chave, valor in trecho["metadata"].items() if valor is not None})
               for url in plano for trecho in salvos[url]]
    for inicio in range(0, len(vetores), 100):
        index.upsert(vectors=vetores[inicio:inicio + 100])
    APLICADA.unlink(missing_ok=True)
    print(f"revertido: {len(vetores)} trechos de {len(plano)} documentos")


if __name__ == "__main__":
    modos = {"backup": backup, "aplicar": aplicar, "verificar": verificar, "reverter": reverter}
    if len(sys.argv) != 2 or sys.argv[1] not in modos:
        sys.exit(f"uso: python -m pipelines.migrations.migra_2026_12_calendario_ano {{{'|'.join(modos)}}}")
    modos[sys.argv[1]]()
