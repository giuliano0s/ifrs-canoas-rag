"""Migração 2026-12: PDFs do portal de ingresso cortados por campus na linha "CAMPUS <unidade>".

Os relatórios "Candidatos por vaga" do portal (CANDIDATO-VAGA-PROVA, -ENEM e -SORTEIO) anunciam cada campus numa
linha "  CAMPUS ALVORADA", em maiúsculas e sem dois-pontos, que o corte por seção de campus não reconhecia; como o
PDF cita Canoas, o filtro de timbre também o deixava passar, e o relatório entrava com as linhas de todos os campi,
o trecho do meio da tabela sem dizer o campus. O corte passou a reconhecer essa linha no portal de ingresso
(`secoes_de_campus` em pipelines/chunker.py). Esta migração aplica o corte aos PDFs que já estão na base, porque o
PDF não mudou e a ingestão diária não o reprocessa (o source_hash é o mesmo).

Escopo, achado na base viva sem lista fixa: PDF do portal (fora dos editais da Reitoria e dos avisos de lista de
pessoas) cujo texto gravado tem conteúdo que a regra nova corta (as seções do texto mudam com o endereço do portal),
e cujo PDF, baixado de novo, tem o mesmo source_hash, passa pelo caminho de seções do chunker e dá trechos
diferentes dos gravados. O reprocessamento é o da ingestão (`parse_pdf`, `chunks_de_pdf`, `ingest_chunks`), com o
published_at gravado (o mesmo PDF, a mesma data) e o source_hash do PDF; as etiquetas de curso voltam na fase de
curso da ingestão diária seguinte, como em todo trecho regravado.

O código do corte precisa estar no main antes da próxima ingestão diária.

USO (nesta ordem; requer UPSTASH_WRITE_API_KEY e GEMINI_API_KEY_T1; OPENAI_API_KEY só se o parser estruturar algo):
  python -m pipelines.migrations.migra_2026_12_relatorios_por_campus backup     # salva trechos e vetores, relê os PDFs e monta o plano (sem escrita)
  python -m pipelines.migrations.migra_2026_12_relatorios_por_campus aplicar    # insere os trechos novos e só depois apaga as sobras
  python -m pipelines.migrations.migra_2026_12_relatorios_por_campus verificar
  python -m pipelines.migrations.migra_2026_12_relatorios_por_campus reverter   # apaga os trechos do plano e regrava os do backup
"""

import json
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(RAIZ))
os.chdir(RAIZ)

from dotenv import load_dotenv

load_dotenv(RAIZ / ".env")

from pipelines.chunker import chunks_de_pdf, e_canoas, secoes_de_campus
from pipelines.config import HEADERS, INGRESSO_URL, index
from pipelines.crawler import download_pdf_bytes
from pipelines.hashing import source_hash
from pipelines.ingest import ingest_chunks
from pipelines.parser_pdf import parse_pdf

BACKUP = RAIZ / "backups" / "migracao_2026_12_relatorios_por_campus.json"
PLANO = RAIZ / "backups" / "migracao_2026_12_relatorios_por_campus_plano.json"
# relatorio cujo texto novo o backup imprime inteiro, para conferir que so Canoas ficou e que o trecho diz o campus
CONFERIR = "/2027/wp-content/uploads/sites/39/2026/10/CANDIDATO-VAGA-ENEM.pdf"
# caminhos do parser que nao passam pelo corte por secao de campus
SEM_SECOES = ("lista_nomes", "is_vagas", "is_schedule", "is_calendar", "is_scanned", "pii_blocked", "outro_campus")


def _ordem(identificador):
    sufixo = identificador.rsplit("#", 1)[-1]
    return int(sufixo) if sufixo.isdigit() else 0


def _muda_o_corte(texto, url):
    # a linha "CAMPUS <unidade>" muda as secoes do texto: com o endereco do portal contra sem endereco (a regra antiga)
    return secoes_de_campus(texto, url) != secoes_de_campus(texto)


def _pdfs_do_portal():
    """PDFs do portal de ingresso na base, com os trechos na ordem do documento.

    Returns:
        {url: [{"id", "metadata"}]}, sem os editais da Reitoria (edital_url) e os avisos de lista de pessoas.
    """
    documentos, cursor = {}, ""
    while True:
        resposta = index.range(cursor=cursor, limit=1000, include_metadata=True)
        for vetor in resposta.vectors:
            meta = vetor.metadata or {}
            url = meta.get("source_url") or ""
            if meta.get("type") == "pdf" and url.startswith(INGRESSO_URL) and not meta.get("edital_url"):
                documentos.setdefault(url, []).append({"id": vetor.id, "metadata": meta})
        cursor = resposta.next_cursor
        if cursor == "":
            break
    for trechos in documentos.values():
        trechos.sort(key=lambda trecho: _ordem(trecho["id"]))
    return {url: trechos for url, trechos in documentos.items()
            if not any(trecho["metadata"].get("lista_nomes") for trecho in trechos)}


def _releitura(url, trechos):
    """Relê um PDF pelo caminho da ingestão e devolve os trechos que ela gravaria hoje.

    Args:
        url: endereço do PDF.
        trechos: trechos gravados do documento, na ordem.

    Returns:
        (trechos novos com id url#i, texto relido, motivo): a lista vazia quando o documento fica como está, com o
        motivo.
    """

    # mesmo PDF da base: o hash do arquivo baixado tem que ser o gravado
    gravado = trechos[0]["metadata"]
    conteudo = download_pdf_bytes(url, HEADERS)
    if not conteudo:
        return [], "", "download falhou"
    if source_hash(conteudo) != gravado.get("source_hash"):
        return [], "", "o PDF mudou desde a ingestão (a ingestão diária o reprocessa)"

    # parse da ingestao; so o caminho de secoes passa pelo corte
    resultado = parse_pdf({"url": url, "size_kb": round(len(conteudo) / 1024, 2), "parent": ""}, conteudo)
    if not resultado or not resultado.get("text"):
        return [], "", "parse sem texto"
    caminho = next((marca for marca in SEM_SECOES if resultado.get(marca)), None)
    if caminho:
        return [], "", f"o parser segue outro caminho ({caminho})"
    if not _muda_o_corte(resultado["text"], url):
        return [], "", "a regra nova não muda o corte do texto relido"

    # trechos pelo chunker, com a data gravada e o hash do PDF
    pdf = {"source_url": url, "title": resultado.get("title", ""), "type": "pdf",
           "published_at": resultado.get("published_at") or gravado.get("published_at"),
           "source_hash": source_hash(conteudo), "text": resultado["text"]}
    novos = chunks_de_pdf(pdf)
    for posicao, trecho in enumerate(novos):
        trecho["id"] = f"{trecho['source_url']}#{posicao}"
    if [trecho["text"] for trecho in novos] == [trecho["metadata"].get("text") for trecho in trechos]:
        return [], "", "trechos iguais aos gravados"
    return novos, resultado["text"], ""


def _resumo(url, trechos, novos, texto):
    # linha do plano: trechos antes e depois, campi cortados e o que sobra sem secao de Canoas
    secoes = secoes_de_campus(texto, url) or []
    cortados = sorted({campus for campus, _ in secoes if campus and not e_canoas(campus)})
    de_canoas = sum(1 for campus, _ in secoes if campus and e_canoas(campus))
    caracteres = (sum(len(trecho["metadata"].get("text") or "") for trecho in trechos), sum(len(t["text"]) for t in novos))
    print(f"  {url}\n    trechos {len(trechos)} -> {len(novos)}, caracteres {caracteres[0]} -> {caracteres[1]}; "
          f"secoes de Canoas {de_canoas}; {len(cortados)} campi cortados: {', '.join(cortados)}")
    if not de_canoas:
        print(f"    sem secao de Canoas; sobra: {[trecho['text'][:200] for trecho in novos]}")


def backup():
    # o backup de uma migracao ja aplicada e o unico jeito de reverte-la: nunca e sobrescrito
    if BACKUP.exists():
        sys.exit(f"backup já existe em {BACKUP}; apague-o à mão só se a migração não foi aplicada")

    # candidatos: o texto gravado tem conteudo que a regra nova corta
    documentos = _pdfs_do_portal()
    candidatos = {url: trechos for url, trechos in documentos.items()
                  if _muda_o_corte("\n".join(trecho["metadata"].get("text") or "" for trecho in trechos), url)}
    print(f"PDFs do portal na base: {len(documentos)}; com conteúdo que a regra nova corta: {len(candidatos)}")

    # releitura de cada candidato e plano
    plano = {}
    for url, trechos in candidatos.items():
        novos, relido, motivo = _releitura(url, trechos)
        if not novos:
            print(f"  {url}\n    fica como está: {motivo}")
            continue
        plano[url] = {"source_hash": trechos[0]["metadata"].get("source_hash"), "chunks": novos}
        _resumo(url, trechos, novos, relido)
        if url.endswith(CONFERIR):
            for trecho in novos:
                print(f"    --- {trecho['id']} ---\n{trecho['text']}")

    # backup com vetor e metadata dos trechos gravados dos documentos do plano
    salvos = {}
    for url in plano:
        ids = [trecho["id"] for trecho in candidatos[url]]
        salvos[url] = [{"id": vetor.id, "vector": list(vetor.vector), "metadata": vetor.metadata}
                       for inicio in range(0, len(ids), 100)
                       for vetor in index.fetch(ids=ids[inicio:inicio + 100], include_vectors=True, include_metadata=True)
                       if vetor]
    BACKUP.parent.mkdir(exist_ok=True)
    BACKUP.write_text(json.dumps(salvos, ensure_ascii=False), encoding="utf-8")
    PLANO.write_text(json.dumps(plano, ensure_ascii=False), encoding="utf-8")
    print(f"backup: {sum(len(trechos) for trechos in salvos.values())} trechos de {len(salvos)} documentos -> {BACKUP}")
    print(f"plano: {sum(len(doc['chunks']) for doc in plano.values())} trechos -> {PLANO}")


def aplicar():
    if not BACKUP.exists() or not PLANO.exists():
        sys.exit("rode o backup antes")
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))

    # documento que mudou na base depois do backup fica de fora: a ingestao ja o regravou
    aplicaveis = {}
    for url, doc in plano.items():
        atual = index.fetch(ids=[salvos[url][0]["id"]], include_metadata=True)[0]
        if atual and (atual.metadata or {}).get("source_hash") == doc["source_hash"]:
            aplicaveis[url] = doc
        else:
            print(f"  {url}: mudou na base depois do backup, fica de fora")

    # insere os novos antes de apagar o que sobrou do antigo (nunca deleta sem repor)
    novos = [trecho for doc in aplicaveis.values() for trecho in doc["chunks"]]
    ingest_chunks(novos)
    ids_novos = {trecho["id"] for trecho in novos}
    sobras = [trecho["id"] for url in aplicaveis for trecho in salvos[url] if trecho["id"] not in ids_novos]
    for inicio in range(0, len(sobras), 1000):
        index.delete(ids=sobras[inicio:inicio + 1000])
    print(f"aplicado: {len(novos)} trechos em {len(aplicaveis)} documentos; {len(sobras)} ids antigos removidos")


def verificar():
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))

    # cada documento do plano: os trechos novos na base com o texto do plano, e nenhuma sobra
    for url, doc in plano.items():
        ids_novos = [trecho["id"] for trecho in doc["chunks"]]
        presentes = index.fetch(ids=ids_novos, include_metadata=True)
        iguais = sum(1 for vetor, trecho in zip(presentes, doc["chunks"])
                     if vetor and (vetor.metadata or {}).get("text") == trecho["text"])
        sobras = [trecho["id"] for trecho in salvos[url] if trecho["id"] not in set(ids_novos)]
        restantes = sum(1 for vetor in (index.fetch(ids=sobras) if sobras else []) if vetor)
        print(f"  {url}: {iguais}/{len(ids_novos)} trechos novos na base; {restantes}/{len(sobras)} sobras ainda na base")

    # a base inteira: PDF do portal com conteudo que a regra nova ainda corta
    restantes = [url for url, trechos in _pdfs_do_portal().items()
                 if _muda_o_corte("\n".join(trecho["metadata"].get("text") or "" for trecho in trechos), url)]
    print(f"PDFs do portal com conteúdo que a regra nova ainda corta: {len(restantes)} {restantes}")


def reverter():
    # o metadata volta sem campo nulo: o filtro de campus do atendimento descarta chunk com campo nulo
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))
    ids_plano = [trecho["id"] for doc in plano.values() for trecho in doc["chunks"]]
    for inicio in range(0, len(ids_plano), 1000):
        index.delete(ids=ids_plano[inicio:inicio + 1000])
    vetores = [(trecho["id"], trecho["vector"], {chave: valor for chave, valor in trecho["metadata"].items() if valor is not None})
               for trechos in salvos.values() for trecho in trechos]
    for inicio in range(0, len(vetores), 100):
        index.upsert(vectors=vetores[inicio:inicio + 100])
    print(f"revertido: {len(vetores)} trechos de {len(salvos)} documentos")


if __name__ == "__main__":
    modos = {"backup": backup, "aplicar": aplicar, "verificar": verificar, "reverter": reverter}
    if len(sys.argv) != 2 or sys.argv[1] not in modos:
        sys.exit(f"uso: python -m pipelines.migrations.migra_2026_12_relatorios_por_campus {{{'|'.join(modos)}}}")
    modos[sys.argv[1]]()
