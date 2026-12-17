"""Testes da conferencia do calendario estruturado contra o texto do PDF (pipelines/parser_pdf.py), sem rede.

Uso, a partir da raiz: python -m tests.test_confere_calendario
"""
import fitz

from pipelines import parser_pdf
from pipelines.chunker import chunks_de_calendario
from pipelines.parser_pdf import (_CABECALHO_MES, _MARCAS_DIRECAO, CAMPOS_DE_DIVERGENCIA, LinhaDeTabela,
                                  _linhas_da_tabela, _revisao_do_calendario, calendario_divergente, confere_calendario,
                                  extract_calendar_text, linhas_das_tabelas, structure_calendar_text,
                                  tabelas_do_calendario, texto_com_tabelas)

# texto posicional do calendario 2026 com as duas linhas de tabela de ano errado do proprio PDF
CRU = "\n".join([
    "(JANEIRO 2026) 19 - Início do curso de verão PROFMAT",
    "(FEVEREIRO 2026) 04 - Término do curso de verão PROFMAT",
    "(FEVEREIRO 2026) 23 - Início do primeiro trimestre - Cursos técnicos Integrados",
    "(MARÇO 2026) 09 a 13 - Semana de Valorização de Mulheres que Fizeram História (Lei 14.986/2024)",
    "(MARÇO 2026) 20 - Formatura cursos superiores 2025-2",
    "(JULHO 2026) 25 - Dia da Mulher Negra (instituído pela Lei 12.987/2014)",
    "(SETEMBRO 2026) 08 - Início do terceiro trimestre",
    "(DEZEMBRO 2026) 18 - Último dia letivo",
    "(JANEIRO 2027) 18 - Início do curso de verão PROFMAT",
    "(FEVEREIRO 2027) 04 - Término do curso de verão PROFMAT",
    "(FEVEREIRO 2027) 3º Trimestre",
    "(FEVEREIRO 2027) 08/09/2028 a 18/12/2026",
    "(FEVEREIRO 2027) Stricto Sensu",
    "(FEVEREIRO 2027) Disciplinas de verão",
    "(FEVEREIRO 2027) 20/01/2025 a 06/02/2025",
])

LIMPO = "\n".join([
    "Ano do calendário: 2026",
    "Início do curso de verão PROFMAT: 19 de janeiro de 2026.",
    "Término do curso de verão PROFMAT: 04 de fevereiro de 2026.",
    "Início do primeiro trimestre - Cursos técnicos Integrados: 23 de fevereiro de 2026.",
    "Semana de Valorização de Mulheres que Fizeram História (Lei 14.986/2024): 09 a 13 de março de 2026.",
    "Formatura cursos superiores 2025-2: 20 de março de 2026.",
    "Dia da Mulher Negra (instituído pela Lei 12.987/2014): 25 de julho de 2026.",
    "Semana Cultural Interescolar (Lei 14.988/2024): outubro de 2026.",
    "Início do terceiro trimestre: 08 de setembro de 2026.",
    "Último dia letivo: 18 de dezembro de 2026.",
    "Início do curso de verão PROFMAT: 18 de janeiro de 2027.",
    "Término do curso de verão PROFMAT: 04 de fevereiro de 2027.",
    "Integrados ao Ensino Médio, 3º trimestre: 08 de setembro de 2026 a 18 de dezembro de 2026.",
])

# o mesmo texto sem as tabelas, que sao lidas celula a celula
CRU_SEM_TABELAS = "\n".join(CRU.split("\n")[:-5])

TRIMESTRE_CERTO = "Integrados ao Ensino Médio, 3º trimestre: 08 de setembro de 2026 a 18 de dezembro de 2026."
TRIMESTRE_ERRADO = "Integrados ao Ensino Médio, 3º trimestre: 08 de setembro de 2028 a 18 de dezembro de 2026."
VERAO_ERRADO = "Stricto Sensu, disciplinas de verão: 20 de janeiro de 2025 a 06 de fevereiro de 2025."
COM_OS_DOIS_ERROS = LIMPO.replace(TRIMESTRE_CERTO, TRIMESTRE_ERRADO) + "\n" + VERAO_ERRADO
# leitura sem ano errado que perde quatro datas, mais divergencias de dia e mes que as tres de ano da leitura com os erros
SEM_QUATRO_DATAS = "\n".join(linha for linha in LIMPO.split("\n") if linha not in (
    "Último dia letivo: 18 de dezembro de 2026.", TRIMESTRE_CERTO,
    "Dia da Mulher Negra (instituído pela Lei 12.987/2014): 25 de julho de 2026.",
    "Formatura cursos superiores 2025-2: 20 de março de 2026.",
    "Início do primeiro trimestre - Cursos técnicos Integrados: 23 de fevereiro de 2026."))


def _contagem(conferida):
    return {campo: len(getattr(conferida, campo)) for campo in CAMPOS_DE_DIVERGENCIA}


def testar_ano_fora():
    # os dois erros reais da base: as tres datas com ano fora de 2026 e 2027, que a conferencia de dia e mes nao via
    conferida = confere_calendario(CRU, COM_OS_DOIS_ERROS)
    assert conferida.ano_fora == [(20, 1, 2025), (6, 2, 2025), (8, 9, 2028)], conferida.ano_fora
    assert conferida.omitidas == [] and conferida.inventadas == [] and conferida.ano_divergente == []

    # a data so com mes e ano tambem conta, e a de dia/mes/ano escrita com barras
    assert confere_calendario(CRU, LIMPO + "\nJogos interclasses: data a definir de outubro de 2028.").ano_fora == [(None, 10, 2028)]
    assert confere_calendario(CRU, LIMPO + "\nÚltimo dia letivo: 18/12/2024.").ano_fora == [(18, 12, 2024)]

    # saida limpa: ano de lei, de semestre ou de edicao nao e data, e janeiro e fevereiro do ano seguinte valem
    assert _contagem(confere_calendario(CRU, LIMPO)) == {"omitidas": 0, "inventadas": 0, "ano_fora": 0, "ano_divergente": 0}
    for linha in ("Lei 14.986/2024: 09 a 13 de março de 2026.", "Dia da Mulher Negra (Lei 12.987/2014): 25 de julho de 2026.",
                  "Formatura cursos superiores 2025-2: 20 de março de 2026.", "Edital 2025/1 publicado: 20 de março de 2026.",
                  "Semana Pedagógica 2025 (a definir): fevereiro de 2026."):
        assert confere_calendario(CRU, LIMPO + "\n" + linha).ano_fora == [], linha

    # sem a linha do ano do calendario nao ha janela para conferir
    assert confere_calendario(CRU, TRIMESTRE_ERRADO).ano_fora == []
    print("ok: ano fora do calendario")


def testar_ano_divergente():
    # dentro dos dois anos, o ano que o PDF nao da ao mesmo dia e mes; o 3o trimestre traz 2026 na grade e 2028 na tabela
    assert confere_calendario(CRU, LIMPO + "\nInício do terceiro trimestre: 08 de setembro de 2027.").ano_divergente == [(8, 9, 2027)]
    assert confere_calendario(CRU, LIMPO + "\nInício do curso de verão PROFMAT: 19 de janeiro de 2027.").ano_divergente == [(19, 1, 2027)]
    assert confere_calendario(CRU, LIMPO + "\nÚltimo dia letivo: 18/12/2027.").ano_divergente == [(18, 12, 2027)]

    # passam: o mesmo dia e mes em dois anos do PDF, data sem dia, e dia e mes que o PDF nao traz com ano
    assert confere_calendario(CRU, LIMPO + "\nTérmino do curso de verão: 04 de fevereiro de 2027.").ano_divergente == []
    assert confere_calendario(CRU, LIMPO + "\nRecesso: janeiro de 2027.").ano_divergente == []
    assert confere_calendario(CRU, LIMPO + "\nEvento: 10 de maio de 2027.").ano_divergente == []
    print("ok: ano divergente do PDF")


def testar_revisao_e_divergencia():
    # a data cujo dia e mes o PDF traz no ano do calendario vai com o ano certo; a que ele so traz fora, com a ordem de remover
    conferida = confere_calendario(CRU, COM_OS_DOIS_ERROS)
    assert conferida.ano_no_pdf == {(20, 1, 2025): [], (6, 2, 2025): [], (8, 9, 2028): [2026]}, conferida.ano_no_pdf
    revisao = _revisao_do_calendario(conferida)
    assert "08/09/2028 -> 08/09/2026" in revisao
    assert "remova a linha de cada uma, sem trocar a data por 'data a definir': 20/01/2025, 06/02/2025" in revisao

    # o ano inventado para a data herdada de outro ano tambem sai; a data so com mes e ano vai para conferir
    revisao = _revisao_do_calendario(confere_calendario(
        CRU, LIMPO + "\nDisciplinas de verão: data a definir de 2026 a 06 de fevereiro de 2026.\nJogos: outubro de 2028."))
    assert "remova a linha de cada uma, sem trocar a data por 'data a definir': 06/02/2026" in revisao
    assert "corrija o ano pelo documento ou remova a linha: 10/2028" in revisao
    assert _revisao_do_calendario(confere_calendario(CRU, LIMPO)) == ""
    assert calendario_divergente({"omitidas": 0, "inventadas": 0, "ano_fora": 1, "ano_divergente": 0, "leituras": 3})
    assert not calendario_divergente({"omitidas": 0, "inventadas": 0, "ano_fora": 0, "ano_divergente": 0, "leituras": 1})
    assert not calendario_divergente(None)
    print("ok: revisao e divergencia")


def _estruturar_com(leituras, cru=CRU, tabelas=()):
    """Roda structure_calendar_text com um LLM falso que devolve as leituras dadas, em ordem.

    Args:
        leituras: textos devolvidos a cada chamada.
        cru: texto posicional do calendario.
        tabelas: linhas das tabelas do fim.

    Returns:
        Trio (texto escolhido, conferencia, prompts recebidos pelo LLM falso).
    """
    prompts, fila = [], list(leituras)

    def completar_falso(prompt, **_):
        prompts.append(prompt)
        return fila.pop(0)

    original = parser_pdf.llm.completar
    parser_pdf.llm.completar = completar_falso
    try:
        texto, conferencia = structure_calendar_text(cru, tabelas)
    finally:
        parser_pdf.llm.completar = original
    return texto, conferencia, prompts


def testar_melhor_leitura():
    # a leitura sem ano errado vence a com menos datas omitidas, e a releitura leva as datas de ano errado
    texto, conferencia, prompts = _estruturar_com([COM_OS_DOIS_ERROS, SEM_QUATRO_DATAS, COM_OS_DOIS_ERROS])
    assert texto == SEM_QUATRO_DATAS
    assert conferencia == {"omitidas": 4, "inventadas": 0, "ano_fora": 0, "ano_divergente": 0, "leituras": 3}, conferencia
    assert "Revisao da leitura anterior" not in prompts[0]
    assert "08/09/2028" in prompts[1].split("Revisao da leitura anterior")[1]

    # a primeira leitura limpa encerra
    texto, conferencia, prompts = _estruturar_com([LIMPO, COM_OS_DOIS_ERROS])
    assert texto == LIMPO and conferencia["leituras"] == 1 and len(prompts) == 1
    print("ok: melhor leitura")


# tabelas do fim do calendario 2026, como o PDF as traz: a ponta de 2028 e a linha herdada de 2025 sao erros dele
GRADUACAO = [["Nível", "Graduação", None], ["", "1º Semestre", "2º Semestre"],
             ["Período Letivo", "23/02/2026 a 03/07/2026", "27/07/2026 a 11/12/2026"],
             ["Matrícula Online", "12 a 14/01/2026", "20 a 22/07/2026"],
             ["Homologação dos Ajustes", "02/03/2026", "não haverá"]]
INTEGRADOS = [["Nível", "Integrados ao Ensino Médio"], ["3º Trimestre", "08/09/2028 a 18/12/2026"]]
STRICTO = [["Nível", "Stricto Sensu", None], ["Disciplinas de verão", "20/01/2025 a 06/02/2025", None],
           ["", "1º Semestre", "2º Semestre"], ["Período Letivo", "12/03/2026 a 10/07/2026", "29/07/2026 a 27/11/2026"],
           ["Recesso entre os períodos letivos", "13/07/2026 a 28/07/2026", None]]
FERIADOS = [["Feriados e Dias Não Letivos do campus", None], ["Período letivo: 23/02/2026 a 18/12/2026", None],
            ["Data", "Descrição"], ["17/02/2026", "Carnaval"]]
LINHAS_CERTAS = [
    "Graduação, Período Letivo, 1º Semestre: 23 de fevereiro a 03 de julho de 2026.",
    "Graduação, Período Letivo, 2º Semestre: 27 de julho a 11 de dezembro de 2026.",
    "Graduação, Matrícula Online, 1º Semestre: 12 a 14 de janeiro de 2026.",
    "Graduação, Matrícula Online, 2º Semestre: 20 a 22 de julho de 2026.",
    "Graduação, Homologação dos Ajustes, 1º Semestre: 02 de março de 2026.",
    "Graduação, Homologação dos Ajustes, 2º Semestre: não haverá.",
    "Integrados ao Ensino Médio, 3º Trimestre: 08 de setembro a 18 de dezembro de 2026.",
    "Stricto Sensu, Período Letivo, 1º Semestre: 12 de março a 10 de julho de 2026.",
    "Stricto Sensu, Período Letivo, 2º Semestre: 29 de julho a 27 de novembro de 2026.",
    "Stricto Sensu, Recesso entre os períodos letivos: 13 a 28 de julho de 2026.",
    "Carnaval (feriado ou dia não letivo do campus): 17 de fevereiro de 2026.",
]


def testar_tabelas_do_fim():
    # rotulo, coluna e data de cada celula; a ponta de 2028 leva o ano que o PDF da ao dia, e a linha so de 2025 sai
    tabelas = [linha for celulas in (GRADUACAO, INTEGRADOS, STRICTO, FERIADOS) for linha in _linhas_da_tabela(celulas)]
    assert LinhaDeTabela("Graduação, Matrícula Online, 1º Semestre", "12 a 14/01/2026") in tabelas
    assert linhas_das_tabelas(CRU_SEM_TABELAS, tabelas, 2026) == LINHAS_CERTAS

    # sem o dia 08/09 de 2026 em nenhum outro ponto do PDF, nao ha ano certo para a ponta de 2028, e a linha sai
    sem_setembro = "\n".join(linha for linha in CRU_SEM_TABELAS.split("\n") if "SETEMBRO" not in linha)
    assert not any("3º Trimestre" in linha for linha in linhas_das_tabelas(sem_setembro, tabelas, 2026))

    # linha toda de outro ano sai, mesmo quando o PDF traz os mesmos dias no ano do calendario
    assert linhas_das_tabelas(CRU_SEM_TABELAS, [LinhaDeTabela("Período letivo", "08/09/2025 a 18/12/2025")], 2026) == []

    # virada de ano, celula com mais que uma data e data sem espaco depois do "a"
    assert linhas_das_tabelas("", [LinhaDeTabela("Vigência", "15/12/2026 a 20/12/2027")], 2026) == [
        "Vigência: 15 de dezembro de 2026 a 20 de dezembro de 2027."]
    outras = [LinhaDeTabela("Recesso", "21/12/2026 a 05/01/2027"), LinhaDeTabela("Períodos", "19/02/2026 a 09/08/2026 Exames: 12/08/2026"),
              LinhaDeTabela("Matrícula Online", "05/02/2026 a07/02/2026")]
    assert linhas_das_tabelas("", outras, 2026) == [
        "Recesso: 21 de dezembro de 2026 a 05 de janeiro de 2027.", "Períodos: 19/02/2026 a 09/08/2026 Exames: 12/08/2026.",
        "Matrícula Online: 05/02/2026 a07/02/2026."]

    # o LLM so recebe as observacoes dos meses; as linhas das tabelas entram depois, e a conferencia ve o texto inteiro
    meses = "\n".join(linha for linha in LIMPO.split("\n") if linha != TRIMESTRE_CERTO)
    texto, conferencia, prompts = _estruturar_com([meses], CRU_SEM_TABELAS, tabelas)
    assert texto == meses + "\n" + "\n".join(LINHAS_CERTAS)
    assert conferencia == {"omitidas": 0, "inventadas": 0, "ano_fora": 0, "ano_divergente": 0, "leituras": 1}, conferencia
    assert "12 a 14/01/2026" not in prompts[0] and "não haverá" not in prompts[0]

    # leitura sem o ano na primeira linha nao vale; sem nenhuma valida, volta o texto do PDF com as tabelas
    texto, conferencia, _ = _estruturar_com(["Ano do calendario: a definir"] * 3, CRU_SEM_TABELAS, tabelas)
    assert conferencia is None and texto == texto_com_tabelas(CRU_SEM_TABELAS, tabelas)
    print("ok: tabelas do fim")


def testar_formato_das_tabelas():
    # feriado que dura mais de um dia tambem entra
    recesso = FERIADOS + [["08 a 10/02/2027", "Recesso de Carnaval"]]
    assert _linhas_da_tabela(recesso)[-1] == LinhaDeTabela("Recesso de Carnaval (feriado ou dia não letivo do campus)", "08 a 10/02/2027")

    # duas tabelas de nivel lidas como uma: cada linha fica com o nivel dela
    assert _linhas_da_tabela(GRADUACAO + [[*linha, None] for linha in INTEGRADOS]) == (
        _linhas_da_tabela(GRADUACAO) + _linhas_da_tabela(INTEGRADOS))

    # formato que o codigo nao conhece volta inteiro para o texto: tres colunas nos feriados, data no lugar do nome da
    # coluna (rotulo mesclado na vertical) e data no lugar do rotulo
    for celulas in ([["Feriados e Dias Não Letivos", None, None], ["Data", "Dia", "Descrição"], ["17/02/2026", "ter", "Carnaval"]],
                    [*GRADUACAO[:2], ["Ajustes", "15/01/2026", "30/07/2026"], ["", "22 a 24/02/2026", "03/08/2026"]],
                    INTEGRADOS + FERIADOS):
        assert _linhas_da_tabela(celulas) is None, celulas
    celulas = [["Feriados e Dias Não Letivos", "", ""], ["Data", "Dia", "Descrição"], ["17/02/2026", "ter", "Carnaval"]]
    documento = _pdf_com_tabela(celulas, "12 a 14 - Rematrículas")
    assert tabelas_do_calendario(documento) == [] and "Carnaval" in extract_calendar_text(documento)
    print("ok: formato das tabelas")


def testar_mes_do_evento():
    # o bloco do evento e o do mes em que ele comeca, com o ano desse dia, mesmo quando a linha so traz o ano no fim
    texto = "\n".join(["Ano do calendário: 2026", "Curso de verão: 18 de janeiro a 04 de fevereiro de 2027.",
                       "Recesso: 21 de dezembro de 2026 a 05 de janeiro de 2027.", "Etapa 1: 23 de fevereiro a 03 de julho de 2026.",
                       "Jogos: data a definir de outubro de 2026."])
    blocos = [chunk["text"].split(":")[0].split("eventos de ")[1] for chunk in chunks_de_calendario(texto, {"published_at": "2026"})]
    assert blocos == ["janeiro de 2027", "dezembro de 2026", "fevereiro de 2026", "outubro de 2026"], blocos
    print("ok: mes do evento")


def _pdf_com_tabela(celulas, observacao):
    # pagina com a grade de dias (a palavra "Sáb"), uma observacao a direita dela e uma tabela com bordas abaixo
    documento = fitz.open()
    pagina = documento.new_page()
    for posicao, dia in enumerate(("Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb")):
        pagina.insert_text((40 + 28 * posicao, 80), dia, fontsize=8)
    pagina.insert_text((40, 60), "JANEIRO | 2026", fontsize=8)
    pagina.insert_text((290, 80), observacao, fontsize=8)
    colunas, altura = [80, 220, 360, 500], 20
    for indice, linha in enumerate(celulas):
        for coluna, valor in enumerate(linha):
            retangulo = fitz.Rect(colunas[coluna], 200 + altura * indice, colunas[coluna + 1], 200 + altura * (indice + 1))
            pagina.draw_rect(retangulo)
            pagina.insert_text((retangulo.x0 + 4, retangulo.y0 + 13), valor or "", fontsize=8)
    return documento


def testar_tabela_na_pagina_da_grade():
    # a tabela que divide a pagina com a grade de dias mantem os rotulos, que ficam a esquerda da coluna "Sáb"
    celulas = [["Nível", "Graduação", ""], ["", "1º Semestre", "2º Semestre"], *GRADUACAO[2:]]
    documento = _pdf_com_tabela(celulas, "12 a 14 - Rematrículas")
    assert tabelas_do_calendario(documento) == _linhas_da_tabela(celulas)
    assert extract_calendar_text(documento) == "(JANEIRO 2026) 12 a 14 - Rematrículas"
    print("ok: tabela na pagina da grade")


def testar_faixa_e_dia_partido():
    # "23/03 a 05/04" nao e a faixa "03 a 05/04", e "1 9 a 21" e o dia 19 gravado em duas partes
    cru = "(MARÇO 2027) 23/03 a 05/04 - Inscrições\n(JULHO 2027) 1 9 a 21 - Semana de acolhida\n(JULHO 2027) 2 e 9 - Oficina"
    saida = ("Ano do calendário: 2027\nInscrições: 23 de março a 05 de abril de 2027.\nSemana de acolhida: 19 a 21 de julho de 2027.\n"
             "Oficina: 02 e 09 de julho de 2027.")
    assert _contagem(confere_calendario(cru, saida)) == {"omitidas": 0, "inventadas": 0, "ano_fora": 0, "ano_divergente": 0}
    print("ok: faixa e dia partido")


def testar_marcas_invisiveis():
    # o PDF do calendario 2027 grava um espaco de largura zero depois de cada palavra da grade
    assert "Sáb​".translate(_MARCAS_DIRECAO).strip() == "Sáb"
    assert _CABECALHO_MES.match(" ".join("JANEIRO | 2027​".translate(_MARCAS_DIRECAO).split()))
    print("ok: marcas invisiveis")


if __name__ == "__main__":
    testar_ano_fora()
    testar_ano_divergente()
    testar_revisao_e_divergencia()
    testar_melhor_leitura()
    testar_tabelas_do_fim()
    testar_formato_das_tabelas()
    testar_mes_do_evento()
    testar_tabela_na_pagina_da_grade()
    testar_faixa_e_dia_partido()
    testar_marcas_invisiveis()
