"""Migração 2026-12: tabelas do fim dos calendários 2025 e 2026 com o rótulo certo em cada data.

A extração do calendário perdia os rótulos da tabela da Graduação quando ela divide a página com a grade de
dias de fevereiro: só o que fica à direita da coluna "Sáb" era lido, e o estruturador recebia as datas soltas e
inventava o rótulo. Na base, o calendário 2026 dizia "Graduação, início do 1º semestre: 02 de março" (no PDF,
23/02; 02/03 é a homologação dos ajustes) e o 2025 trocava homologação por processamento. A conferência de datas
não via, porque compara dia, mês e ano, e não o rótulo. O parser passou a ler essas tabelas célula a célula
(`tabelas_do_calendario`, em pipelines/parser_pdf.py) e a escrever as linhas delas sem o LLM.

Esta migração troca, em cada calendário afetado, o bloco das tabelas (da primeira linha da Graduação até o fim)
pelas linhas que o código escreve a partir do PDF baixado. As linhas dos meses ficam como estão na base. O plano
só existe quando o texto novo sai da conferência sem data omitida, inventada nem de ano errado; o `source_hash`
gravado é o do PDF, para a ingestão diária não reprocessá-lo. Não chama o LLM.

USO (nesta ordem; requer UPSTASH_WRITE_API_KEY e GEMINI_API_KEY_T1):
  python -m pipelines.migrations.migra_2026_12_calendario_tabelas backup     # salva os trechos e monta o plano (sem escrita na base)
  python -m pipelines.migrations.migra_2026_12_calendario_tabelas aplicar    # grava os trechos do plano e só depois apaga os ids antigos que sobram
  python -m pipelines.migrations.migra_2026_12_calendario_tabelas verificar
  python -m pipelines.migrations.migra_2026_12_calendario_tabelas reverter   # volta os trechos salvos no backup
"""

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

from pipelines.chunker import chunks_de_pdf
from pipelines.config import index
from pipelines.hashing import source_hash
from pipelines.ingest import ingest_chunks
from pipelines.migrations.migra_2026_12_calendario_ano import (_baixar, _calendarios_na_base, _casa, _contagem, _cru,
                                                               _diferenca, _imprimir_diferenca, _linhas_de_evento,
                                                               _spans_de_gabarito, _texto_do_documento)
from pipelines.parser_pdf import (calendario_divergente, confere_calendario, extract_calendar_text, linhas_das_tabelas,
                                  tabelas_do_calendario)

BACKUP = RAIZ / "backups" / "migracao_2026_12_calendario_tabelas.json"
PLANO = RAIZ / "backups" / "migracao_2026_12_calendario_tabelas_plano.json"
APLICADA = RAIZ / "backups" / "migracao_2026_12_calendario_tabelas_aplicada.json"

# primeira linha do bloco das tabelas no texto da base de cada calendario afetado; dela ate o fim, tudo e tabela
INICIO_DAS_TABELAS = {
    "Calendario-2026-Campus-Canoas.pdf": "Graduação — período letivo do 1º semestre: data a definir de 2026 a 03 de julho de 2026.",
    "Calendario-Academico-2025-do-Campus-Canoas-com-calendario-anexo.pdf":
        "Graduação, 1º semestre, período letivo: data a definir a 04 de julho de 2025.",
}


def _inicio_do_bloco(url):
    return next((linha for sufixo, linha in INICIO_DAS_TABELAS.items() if url.endswith(sufixo)), None)


def _plano_do_documento(url, trechos):
    """Monta os trechos de um calendario com o bloco das tabelas escrito a partir do PDF.

    Args:
        url: endereco do PDF.
        trechos: trechos do documento na base, na ordem dos ids.

    Returns:
        Dict com o "texto" da base, o "novo", a "conferencia" do novo contra o PDF e os "trechos" a gravar.
    """
    texto, conteudo = _texto_do_documento(trechos), _baixar(url)
    cabecalho, *eventos = texto.split("\n")
    corte = eventos.index(_inicio_do_bloco(url))
    with fitz.open(stream=conteudo, filetype="pdf") as documento:
        cru, tabelas = extract_calendar_text(documento), tabelas_do_calendario(documento)
    novo = "\n".join([cabecalho, *eventos[:corte], *linhas_das_tabelas(cru, tabelas, int(cabecalho.rsplit(" ", 1)[-1]))])

    # mesmos campos do documento na base, com o texto novo
    meta = trechos[0]["metadata"]
    pdf = {"source_url": url, "title": meta.get("title", ""), "type": "pdf", "text": novo, "is_calendar": True,
           "source_hash": source_hash(conteudo), "published_at": meta.get("published_at")}
    novos = chunks_de_pdf(pdf)
    for posicao, trecho in enumerate(novos):
        trecho["id"] = f"{url}#{posicao}"
    return {"texto": texto, "novo": novo, "conferencia": _contagem(confere_calendario(_cru(conteudo), novo)), "trechos": novos}


def backup():
    if APLICADA.exists():
        sys.exit(f"migração já aplicada ({APLICADA}); o backup em {BACKUP} é o único jeito de revertê-la")

    salvos, planejados = {}, {}
    for url, trechos in _calendarios_na_base().items():
        if not _inicio_do_bloco(url):
            continue
        plano = _plano_do_documento(url, trechos)
        if calendario_divergente(plano["conferencia"]):
            sys.exit(f"{url}: o texto novo diverge do PDF: {plano['conferencia']}")

        # vetor e metadata dos trechos de hoje
        ids = [trecho["id"] for trecho in trechos]
        salvos[url] = [{"id": vetor.id, "vector": list(vetor.vector), "metadata": vetor.metadata}
                       for inicio in range(0, len(ids), 100)
                       for vetor in index.fetch(ids=ids[inicio:inicio + 100], include_vectors=True, include_metadata=True) if vetor]
        planejados[url] = plano["trechos"]

        # diferenca linha a linha e trechos de gabarito que deixariam de casar
        print(f"\n== {url[-80:]}\n  trechos: {len(trechos)} -> {len(plano['trechos'])} | conferencia {plano['conferencia']}")
        _imprimir_diferenca("linhas", _diferenca(_linhas_de_evento(plano["texto"]), _linhas_de_evento(plano["novo"])), 60)
        antes, depois = ([trecho["metadata"].get("text", "") for trecho in trechos], [trecho["text"] for trecho in plano["trechos"]])
        spans = [(caso, span, _casa(span, antes), _casa(span, depois)) for _, caso, span in _spans_de_gabarito(url)]
        print(f"  gabaritos: {sum(antigo for *_, antigo, _ in spans)} casam antes, {sum(novo for *_, novo in spans)} depois; "
              f"deixam de casar {[(caso, span) for caso, span, antigo, novo in spans if antigo and not novo]}")

    BACKUP.parent.mkdir(exist_ok=True)
    BACKUP.write_text(json.dumps(salvos, ensure_ascii=False), encoding="utf-8")
    PLANO.write_text(json.dumps(planejados, ensure_ascii=False), encoding="utf-8")
    print(f"\nbackup de {sum(map(len, salvos.values()))} trechos -> {BACKUP}\nplano -> {PLANO}")


def aplicar():
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))

    # o documento nao pode ter mudado na base desde o backup
    atuais = _calendarios_na_base()
    for url in plano:
        textos_salvos = {trecho["id"]: trecho["metadata"].get("text") for trecho in salvos[url]}
        if {trecho["id"]: trecho["metadata"].get("text") for trecho in atuais.get(url, [])} != textos_salvos:
            sys.exit(f"os trechos de {url} mudaram desde o backup; refaça o backup")

    # grava os novos antes de apagar o que sobrou do antigo (nunca apaga sem repor)
    novos = [trecho for trechos in plano.values() for trecho in trechos]
    ingest_chunks(novos)
    ids_novos = {trecho["id"] for trecho in novos}
    sobras = [trecho["id"] for url in plano for trecho in salvos[url] if trecho["id"] not in ids_novos]
    if sobras:
        index.delete(ids=sobras)
    APLICADA.write_text(json.dumps({"aplicada_em": datetime.now().isoformat(timespec="seconds"), "documentos": list(plano)},
                                   ensure_ascii=False), encoding="utf-8")
    print(f"aplicado: {len(novos)} trechos em {len(plano)} documentos; {len(sobras)} ids antigos removidos")


def verificar():
    # os trechos do plano estao na base, e o texto remontado deles passa na conferencia contra o PDF
    plano = json.loads(PLANO.read_text(encoding="utf-8"))
    atuais = _calendarios_na_base()
    for url, novos in plano.items():
        trechos = atuais.get(url, [])
        gravados = {trecho["id"]: trecho["metadata"] for trecho in trechos}
        iguais = sum(1 for trecho in novos if all(gravados.get(trecho["id"], {}).get(campo) == trecho.get(campo)
                                                  for campo in ("text", "texto_busca")))
        conferencia = _contagem(confere_calendario(_cru(_baixar(url)), _texto_do_documento(trechos))) if trechos else None
        print(f"  {url[-70:]}: {len(trechos)} trechos na base, {iguais}/{len(novos)} iguais ao plano | conferencia {conferencia}")


def reverter():
    # apaga os ids do plano e regrava os trechos do backup, sem campo nulo no metadata
    salvos = json.loads(BACKUP.read_text(encoding="utf-8"))
    plano = json.loads(PLANO.read_text(encoding="utf-8"))
    ids_plano = [trecho["id"] for trechos in plano.values() for trecho in trechos]
    for inicio in range(0, len(ids_plano), 1000):
        index.delete(ids=ids_plano[inicio:inicio + 1000])
    vetores = [(trecho["id"], trecho["vector"], {chave: valor for chave, valor in trecho["metadata"].items() if valor is not None})
               for trechos in salvos.values() for trecho in trechos]
    for inicio in range(0, len(vetores), 100):
        index.upsert(vectors=vetores[inicio:inicio + 100])
    APLICADA.unlink(missing_ok=True)
    print(f"revertido: {len(vetores)} trechos de {len(salvos)} documentos")


if __name__ == "__main__":
    modos = {"backup": backup, "aplicar": aplicar, "verificar": verificar, "reverter": reverter}
    if len(sys.argv) != 2 or sys.argv[1] not in modos:
        sys.exit(f"uso: python -m pipelines.migrations.migra_2026_12_calendario_tabelas {{{'|'.join(modos)}}}")
    modos[sys.argv[1]]()
