"""Testes do corte por campus na linha "CAMPUS <unidade>" dos PDFs do portal de ingresso (secoes_de_campus e
chunks_de_pdf em pipelines/chunker.py), com textos fixos e sem rede.

Uso, a partir da raiz: python -m tests.test_relatorios_por_campus
"""
from unittest import mock

import fitz

from pipelines import parser_pdf
from pipelines.chunker import chunks_de_pdf, secoes_de_campus

PORTAL = "https://ingresso.ifrs.edu.br/2027/wp-content/uploads/sites/39/2026/10/CANDIDATO-VAGA-ENEM.pdf"
CABECALHO_DA_PAGINA = "PROCESSO SELETIVO 2027/01\n30-10-2026 10:10\nRELATÓRIO CANDIDATOS POR VAGA\n"


def relatorio(blocos):
    """Relatorio de candidatos por vaga no formato do portal: cabecalho da pagina e um bloco por linha "  CAMPUS X".

    Args:
        blocos: lista de (campus em maiusculas, curso, candidatos por vaga), na ordem do relatorio.

    Returns:
        Texto do relatorio como o PyMuPDF extrai.
    """
    texto = CABECALHO_DA_PAGINA
    for campus, curso, concorrencia in blocos:
        texto += (f"  CAMPUS {campus}\n  SUPERIOR\nDISTRIB. VAGAS\nNOME DA VAGA\nINGRESSO\nHOMOLOGADOS\nTOTAL\n"
                  f"CAND. / VAGA\n4127\n{curso} - NOITE\nENEM\n40\n6\n{concorrencia}\n")
    return texto


def pdf_de(url, texto):
    return {"source_url": url, "title": "", "type": "pdf", "published_at": "2026", "source_hash": "abc", "text": texto}


def testar():
    # cinco campi, Canoas continua na pagina seguinte: fica uma secao de Canoas so, com o titulo do relatorio
    cinco = (relatorio([("ALVORADA", "TECNOLOGIA EM PRODUÇÃO MULTIMÍDIA", "2.00"),
                        ("BENTO GONÇALVES", "TECNOLOGIA EM ANÁLISE E DESENVOLVIMENTO DE SISTEMAS", "2.17"),
                        ("CANOAS", "TECNOLOGIA EM ANÁLISE E DESENVOLVIMENTO DE SISTEMAS", "6.67")])
             + relatorio([("CANOAS", "TECNOLOGIA EM LOGÍSTICA", "1.00"), ("CAXIAS DO SUL", "ENGENHARIA DE PRODUÇÃO", "1.86"),
                          ("VIAMÃO", "TECNOLOGIA EM GESTÃO AMBIENTAL", "0.40")]))
    secoes = secoes_de_campus(cinco, PORTAL)
    assert [campus for campus, _ in secoes] == [None, "Alvorada", "Bento Gonçalves", "Canoas", "Caxias do Sul", "Viamão"]
    chunks = chunks_de_pdf(pdf_de(PORTAL, cinco))
    assert len(chunks) == 1
    texto = chunks[0]["text"]
    assert texto.startswith("[Edital, seção do Campus Canoas]\n" + CABECALHO_DA_PAGINA + "  CAMPUS CANOAS\n")
    assert texto.count("[Edital, seção do Campus Canoas]") == 1
    assert "6.67" in texto and "TECNOLOGIA EM LOGÍSTICA" in texto
    for outro in ("ALVORADA", "BENTO", "CAXIAS", "VIAMÃO", "2.17", "1.86", "MULTIMÍDIA"):
        assert outro not in texto, outro
    assert all(chunk.get("campus_scope") is None for chunk in chunks)
    # sem o endereco nao se sabe que o documento e do portal, e a linha nao conta
    assert secoes_de_campus(cinco) is None

    # tres campi, um repetido: quatro linhas, tres unidades distintas, nao corta
    tres = relatorio([("ALVORADA", "TECNOLOGIA EM PRODUÇÃO MULTIMÍDIA", "2.00"), ("CANOAS", "LOGÍSTICA", "1.00"),
                      ("VIAMÃO", "GESTÃO AMBIENTAL", "0.40"), ("VIAMÃO", "AGROECOLOGIA", "0.50")])
    assert secoes_de_campus(tres, PORTAL) is None
    assert [chunk["text"] for chunk in chunks_de_pdf(pdf_de(PORTAL, tres))] == [tres]

    # documento do site de Canoas e documento fora do portal com o mesmo formato ficam inteiros
    canoas = "https://ifrs.edu.br/canoas/wp-content/uploads/sites/6/2026/10/CANDIDATO-VAGA.pdf"
    rede = "https://ifrs.edu.br/site/midias/arquivos/plano_de_acao.pdf"
    for url in (canoas, rede):
        assert secoes_de_campus(cinco, url) is None
        assert [chunk["text"] for chunk in chunks_de_pdf(pdf_de(url, cinco))] == [cinco], url

    # lista de locais de prova: a linha "CAMPUS X" e o nome de um local, e o de Canoas fica debaixo do campus
    # anterior; o corte tiraria o local de Canoas, entao o documento fica inteiro
    locais = ("LOCAIS DE PROVA/ENDEREÇOS\nALVORADA\nCAMPUS ALVORADA\nRua Professor Darcy Ribeiro, 121\n"
              "BENTO GONÇALVES\nCAMPUS BENTO GONÇALVES\nAvenida Osvaldo Aranha, 540\nCANOAS\nUNIVERSIDADE LASALLE\n"
              "Bairro Centro - CANOAS/RS\nERECHIM\nCAMPUS ERECHIM\nRua Domingos Zanella, 104\nFELIZ\nCAMPUS FELIZ\n"
              "Rua Princesa Isabel, 60\n")
    url_locais = "https://ingresso.ifrs.edu.br/2026/wp-content/uploads/sites/37/2025/11/ENDERECOS-locais-de-prova.pdf"
    assert secoes_de_campus(locais, url_locais) is None
    assert [chunk["text"] for chunk in chunks_de_pdf(pdf_de(url_locais, locais))] == [locais]
    print("ok: relatorios por campus")


def testar_quadro_de_vagas():
    # quadro de vagas do portal com a linha "Campus X" sozinha: o estruturador recebe so a secao de Canoas, e sem
    # registro valido entra o texto do PDF sem os outros campi
    url = "https://ingresso.ifrs.edu.br/2025/wp-content/uploads/sites/35/2025/02/ANEXO-I-QUADRO-DE-VAGAS.pdf"
    linhas = ["ANEXO I - QUADRO DE VAGAS", "Vagas oferecidas no processo seletivo de vagas nao preenchidas"] + [
        linha for campus, curso, vagas in (("Alvorada", "Produção Multimídia", 11), ("Canoas", "Logística", 22), ("Feliz", "Letras", 33),
                                           ("Viamão", "Gestão Ambiental", 44))
        for linha in (f"Campus {campus}", f"Tecnologia em {curso}", f"Total de vagas: {vagas}")]
    documento = fitz.open()
    pagina = documento.new_page()
    for posicao, linha in enumerate(linhas):
        pagina.insert_text((50, 60 + 16 * posicao), linha, fontsize=9)
    conteudo = documento.tobytes()

    for registro, esperado in (("Campus Canoas - Logística: 22 vagas", "Campus Canoas - Logística: 22 vagas"), ("", None)):
        with mock.patch.object(parser_pdf, "structure_vagas_table", return_value=registro) as estruturador:
            resultado = parser_pdf.parse_pdf({"url": url, "size_kb": 1, "parent": ""}, conteudo)
        recebido = estruturador.call_args.args[0]
        assert "Logística" in recebido and not any(outro in recebido for outro in ("Alvorada", "Letras", "Viamão")), recebido
        if esperado:
            assert resultado["text"] == esperado and resultado["is_vagas"]
        else:
            assert "Logística" in resultado["text"] and "Multimídia" not in resultado["text"], resultado["text"]
    print("ok: quadro de vagas")


if __name__ == "__main__":
    testar()
    testar_quadro_de_vagas()
