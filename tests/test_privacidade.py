"""A régua da pseudonimização de CPF (src/privacidade.py).

Três garantias, cada uma com o seu jeito de quebrar em silêncio:

1. o CPF EMBUTIDO em texto vira o MESMO código do CPF isolado (links de ficha
   dependem disso), e CNPJ, número longo e celular ficam como vieram;
2. aplicar duas vezes dá o mesmo resultado — a prévia local roda o pipeline por
   cima de Parquet já pseudonimizados, e 16 hex de um código contêm, por acaso,
   11 dígitos seguidos cercados de letras;
3. a expressão SQL (que a exportação usa) e a implementação de referência em
   Python (que a trava usa) são a mesma função — comparadas caso a caso e em fuzz.

Todo CPF daqui é sintético (`cpf_sintetico`: 000000001… com dígito verificador
válido). Nunca copie um número do dado real para este arquivo.
"""

import json
import random
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from src import privacidade  # noqa: E402
from src.privacidade import REGRA_DOCUMENTO, REGRA_NOME, REGRA_TEXTO  # noqa: E402
from tests.conftest import cpf_formatado, cpf_sintetico  # noqa: E402

SAL = "sal-de-teste"
CPF = cpf_sintetico(1)          # 00000000191
OUTRO = cpf_sintetico(2)        # 00000000272
COD = privacidade.codigo(CPF, SAL)
COD_OUTRO = privacidade.codigo(OUTRO, SAL)
# o mesmo CPF com os verificadores trocados: 11 dígitos que não são CPF
SEM_DV = CPF[:9] + "00"
CELULAR = "11987654321"         # DDD + 9 dígitos: 11 dígitos, verificador inválido
CNPJ = "11222333000144"
CNPJ_MASCARA = "11.222.333/0001-44"
# códigos já publicados cujo hex traz 11 dígitos SEGUIDOS cercados de letras — e
# esses 11 dígitos são um CPF de verificador válido, o pior caso da armadilha
PF_COM_11 = f"pf-abc{CPF}de"
H_COM_11 = f"h-f{OUTRO}abcd"


def _sql(valores: list[str | None], regra: str, sal: str = SAL) -> list[str | None]:
    con = duckdb.connect()
    con.execute("CREATE TABLE t (i INTEGER, x VARCHAR)")
    con.executemany("INSERT INTO t VALUES (?, ?)", list(enumerate(valores)))
    saida = con.execute(
        f"SELECT {privacidade.sql_pseudonimo('x', sal, regra)} FROM t ORDER BY i").fetchall()
    con.close()
    return [s[0] for s in saida]


def test_o_codigo_publicado_nao_muda():
    """Os códigos já no ar são sha256(sal || cpf)[:16]: congelado aqui, porque
    mudar a função quebraria todo link de ficha de pessoa física."""
    assert privacidade.dv_valido(CPF) and privacidade.dv_valido(OUTRO)
    assert not privacidade.dv_valido(SEM_DV) and not privacidade.dv_valido(CELULAR)
    assert not privacidade.dv_valido("00000000000")  # passa na conta, não é CPF
    assert COD == "pf-7b03cd73fbc8ad92"
    # valor isolado: mesma saída nas duas implementações e nas três réguas em
    # que o valor inteiro é mascarado
    for regra in (REGRA_NOME, REGRA_DOCUMENTO):
        assert _sql([CPF], regra) == [COD]
        assert privacidade.pseudonimizar_texto(CPF, SAL, regra) == COD


# (entrada, saída na régua de NOME, saída na régua de TEXTO)
CASOS = [
    # --- o padrão medido no dado: razão social de MEI = "NOME + CPF"
    (f"FULANO DE TAL {CPF}", f"FULANO DE TAL {COD}", f"FULANO DE TAL {COD}"),
    (f"{CPF} FULANO DE TAL", f"{COD} FULANO DE TAL", f"{COD} FULANO DE TAL"),
    (f"FULANO{CPF}ME", f"FULANO{COD}ME", f"FULANO{COD}ME"),  # colado em letra
    (f"FULANO ({CPF})", f"FULANO ({COD})", f"FULANO ({COD})"),
    # dois CPFs, com um caractere só entre eles (o delimitador é dividido)
    (f"{CPF} {OUTRO}", f"{COD} {COD_OUTRO}", f"{COD} {COD_OUTRO}"),
    (f"{cpf_formatado(CPF)}/{cpf_formatado(OUTRO)}", f"{COD}/{COD_OUTRO}", f"{COD}/{COD_OUTRO}"),
    # --- CPF formatado: a máscara canônica sempre, com ou sem verificador válido
    (f"PAGTO CPF {cpf_formatado(CPF)} REF AGOSTO", f"PAGTO CPF {COD} REF AGOSTO",
     f"PAGTO CPF {COD} REF AGOSTO"),
    (f"CPF:{cpf_formatado(SEM_DV)}.", f"CPF:{privacidade.codigo(SEM_DV, SAL)}.",
     f"CPF:{privacidade.codigo(SEM_DV, SAL)}."),
    # variações de pontuação vistas no dado: só o último separador muda
    (cpf_formatado(CPF, "/"), COD, COD),
    (cpf_formatado(CPF, "."), COD, COD),
    (cpf_formatado(CPF, " "), COD, COD),
    (cpf_formatado(CPF, " - "), COD, COD),
    (f"{CPF[:9]}-{CPF[9:]}", COD, COD),
    (f"{CPF[:3]}.{CPF[3:9]}-{CPF[9:]}", COD, COD),      # um ponto faltando
    (f"{CPF[:6]}.{CPF[6:9]}-{CPF[9:]}", COD, COD),
    # ...e em texto livre a variação só vale com verificador válido (um IP tem
    # essa forma: 192.168.100.10)
    ("SERVIDOR 192.168.100.10", f"SERVIDOR {privacidade.codigo('19216810010', SAL)}",
     "SERVIDOR 192.168.100.10"),
    (f"CONTA {SEM_DV[:9]}-{SEM_DV[9:]}", f"CONTA {privacidade.codigo(SEM_DV, SAL)}",
     f"CONTA {SEM_DV[:9]}-{SEM_DV[9:]}"),
    # --- 11 dígitos soltos SEM verificador válido: em nome mascara (errar para
    # o lado de mascarar), em texto livre é celular, nota, linha digitável
    (f"CONTATO {CELULAR}", f"CONTATO {privacidade.codigo(CELULAR, SAL)}", f"CONTATO {CELULAR}"),
    (f"NF {SEM_DV} SERIE 1", f"NF {privacidade.codigo(SEM_DV, SAL)} SERIE 1",
     f"NF {SEM_DV} SERIE 1"),
    # --- CNPJ nunca, nem em parte; número mais longo ou mais curto também não
    (CNPJ, CNPJ, CNPJ),
    (f"EMPRESA LTDA {CNPJ}", f"EMPRESA LTDA {CNPJ}", f"EMPRESA LTDA {CNPJ}"),
    (f"EMPRESA {CNPJ_MASCARA} ME", f"EMPRESA {CNPJ_MASCARA} ME", f"EMPRESA {CNPJ_MASCARA} ME"),
    (f"{CPF}000", f"{CPF}000", f"{CPF}000"),            # 14 dígitos que COMEÇAM com um CPF
    (f"000{CPF}", f"000{CPF}", f"000{CPF}"),
    (f"CHAVE 3526{CPF}{OUTRO}{CPF}{OUTRO}", f"CHAVE 3526{CPF}{OUTRO}{CPF}{OUTRO}",
     f"CHAVE 3526{CPF}{OUTRO}{CPF}{OUTRO}"),            # chave de NF-e: 48 dígitos
    (CPF[:10], CPF[:10], CPF[:10]),
    (f"{cpf_formatado(CPF)}5", f"{cpf_formatado(CPF)}5", f"{cpf_formatado(CPF)}5"),
    (f"1{cpf_formatado(CPF)}", f"1{cpf_formatado(CPF)}", f"1{cpf_formatado(CPF)}"),
    ("123.456.789.012", "123.456.789.012", "123.456.789.012"),  # inscrição estadual
    # a máscara colada num grupo pontuado à esquerda é o fim de um número mais
    # longo ('9.000.000.001-00', 12 dígitos): só o verificador válido a faz CPF
    (f"9.{cpf_formatado(SEM_DV)}", f"9.{cpf_formatado(SEM_DV)}", f"9.{cpf_formatado(SEM_DV)}"),
    (f"ITEM 9.{cpf_formatado(CPF)}", f"ITEM 9.{COD}", f"ITEM 9.{COD}"),
    # ...inclusive quando o grupo à esquerda é um CPF que vira código (senão a
    # segunda aplicação decidiria diferente da primeira)
    (f"{cpf_formatado(CPF)}.{cpf_formatado(SEM_DV)}", f"{COD}.{cpf_formatado(SEM_DV)}",
     f"{COD}.{cpf_formatado(SEM_DV)}"),
    (f"{CPF}.{cpf_formatado(SEM_DV)}.{cpf_formatado(OUTRO)}",
     f"{COD}.{cpf_formatado(SEM_DV)}.{COD_OUTRO}", f"{COD}.{cpf_formatado(SEM_DV)}.{COD_OUTRO}"),
    # --- códigos já publicados são átomos, mesmo com 11 dígitos dentro do hex
    (PF_COM_11, PF_COM_11, PF_COM_11),
    (H_COM_11, H_COM_11, H_COM_11),
    (f"FULANO {PF_COM_11}", f"FULANO {PF_COM_11}", f"FULANO {PF_COM_11}"),
    (f"FULANO{PF_COM_11}ME", f"FULANO{PF_COM_11}ME", f"FULANO{PF_COM_11}ME"),
    # o código protege o que é dele, não o vizinho
    (f"{PF_COM_11} {CPF}", f"{PF_COM_11} {COD}", f"{PF_COM_11} {COD}"),
    (f"{CPF}{PF_COM_11}", f"{COD}{PF_COM_11}", f"{COD}{PF_COM_11}"),
    # --- o que não é nada disso passa intacto
    ("FORNECEDOR LTDA", "FORNECEDOR LTDA", "FORNECEDOR LTDA"),
    ("#NULO", "#NULO", "#NULO"),
    ("-1", "-1", "-1"),
    ("", "", ""),
    ('PLACA "VOTE JÁ"; Nº 1 – D’ÁGUA\nLINHA 2', 'PLACA "VOTE JÁ"; Nº 1 – D’ÁGUA\nLINHA 2',
     'PLACA "VOTE JÁ"; Nº 1 – D’ÁGUA\nLINHA 2'),
    ("phph pf- h- pf-123 path", "phph pf- h- pf-123 path", "phph pf- h- pf-123 path"),
    (None, None, None),
]


@pytest.mark.parametrize("regra,coluna", [(REGRA_NOME, 1), (REGRA_TEXTO, 2)])
def test_regua_caso_a_caso_no_sql_e_na_referencia(regra, coluna):
    entradas = [c[0] for c in CASOS]
    esperado = [c[coluna] for c in CASOS]
    assert [privacidade.pseudonimizar_texto(e, SAL, regra) for e in entradas] == esperado
    assert _sql(entradas, regra) == esperado


def test_documento_e_a_regua_de_texto_mais_o_valor_inteiro():
    """NR_DOCUMENTO: valor que é INTEIRO 11 dígitos sempre foi mascarado, com
    qualquer verificador — os códigos publicados não podem mudar. Embutido em
    texto vale a régua de texto livre."""
    entradas = [SEM_DV, CPF, f"RPA{CPF}", f"RECIBO {SEM_DV}", cpf_formatado(CPF, "."), "5020"]
    esperado = [privacidade.codigo(SEM_DV, SAL), COD, f"RPA{COD}", f"RECIBO {SEM_DV}", COD, "5020"]
    assert _sql(entradas, REGRA_DOCUMENTO) == esperado
    assert [privacidade.pseudonimizar_texto(e, SAL, REGRA_DOCUMENTO) for e in entradas] == esperado
    # e é só nela (e na de nome) que o valor inteiro sem verificador é tocado
    assert _sql([SEM_DV], REGRA_TEXTO) == [SEM_DV]


@pytest.mark.parametrize("regra", [REGRA_NOME, REGRA_TEXTO, REGRA_DOCUMENTO])
def test_aplicar_duas_vezes_da_o_mesmo_resultado(regra):
    """A prévia local reexporta Parquet já pseudonimizados: nada pode mudar."""
    uma = _sql([c[0] for c in CASOS], regra)
    assert _sql(uma, regra) == uma
    assert [privacidade.pseudonimizar_texto(u, SAL, regra) for u in uma] == uma
    # e o que saiu não tem mais nada que a trava acuse
    assert [privacidade.cpfs_crus(u, regra) for u in uma] == [0] * len(uma)


def _fuzz(n: int, semente: int) -> list[str]:
    """Textos montados com os pedaços que confundem a régua: CPF válido e
    inválido, com e sem máscara, códigos (inteiros, curtos e longos demais),
    CNPJ, corridas de dígitos de vários tamanhos e separadores."""
    rnd = random.Random(semente)  # noqa: S311 — fuzz reprodutível, não é criptografia

    def pedaco() -> str:
        cpf = cpf_sintetico(rnd.randrange(1, 10**6))
        invalido = cpf[:9] + f"{(int(cpf[9:]) + 1 + rnd.randrange(98)) % 100:02d}"
        return rnd.choice([
            lambda: cpf,
            lambda: invalido,
            lambda: cpf_formatado(rnd.choice([cpf, invalido]),
                                  rnd.choice(["-", "/", ".", " ", " - ", "- ", " -", "", "--"])),
            lambda: rnd.choice([cpf, invalido])[:9] + rnd.choice(["-", "/", " "]) + cpf[9:],
            lambda: (lambda c, a, b: f"{c[:3]}{a}{c[3:6]}{b}{c[6:9]}-{c[9:]}")(
                rnd.choice([cpf, invalido]), rnd.choice([".", ""]), rnd.choice([".", "", " "])),
            lambda: (rnd.choice(["7.", "7.", ".", "a.", "77.", "7 .", "7..", "7-"])
                     + cpf_formatado(rnd.choice([cpf, invalido]), rnd.choice(["-", "-", "/", "."]))
                     + rnd.choice(["", ".", ".8", " "])),
            lambda: "pf-" + "".join(rnd.choice("0123456789" * 4 + "abcdef")
                                    for _ in range(rnd.choice([16, 16, 16, 15, 17]))),
            lambda: "h-" + "".join(rnd.choice("0123456789" * 4 + "abcdef") for _ in range(16)),
            lambda: "".join(rnd.choice("0123456789")
                            for _ in range(rnd.choice([14, 12, 10, 44, 3, 2, 9]))),
            lambda: CNPJ_MASCARA,
            lambda: rnd.choice([" ", ".", "-", "/", ",", ":", "\n", "p", "h", "f", "a", "é", "’",
                                "CPF", " NOME ", "(", "'", "€"]),
            lambda: "".join(rnd.choice("0123456789") for _ in range(rnd.randrange(1, 5))),
            lambda: "".join(rnd.choice("ABC def.-/ ") for _ in range(rnd.randrange(1, 6))),
        ])()

    return ["".join(pedaco() for _ in range(rnd.randrange(1, 7))) for _ in range(n)]


@pytest.mark.parametrize("regra", [REGRA_NOME, REGRA_TEXTO, REGRA_DOCUMENTO])
def test_sql_e_referencia_sao_a_mesma_funcao_em_fuzz(regra):
    """O SQL tokeniza (o RE2 não tem lookaround) e a referência usa lookaround:
    dois caminhos para a mesma régua. Qualquer divergência é bug num dos dois —
    e a trava da exportação, que confere um com o outro, travaria a rotina."""
    sal = "sal com 'aspas' e \\barra"  # o sal entra como literal SQL
    textos = _fuzz(4000, semente=20261119)
    saida = _sql(textos, regra, sal)
    referencia = [privacidade.pseudonimizar_texto(t, sal, regra) for t in textos]
    divergentes = [t for t, s, r in zip(textos, saida, referencia, strict=True) if s != r]
    assert not divergentes, f"{len(divergentes)} divergências, a primeira: {divergentes[0]!r}"
    assert sum(s != t for s, t in zip(saida, textos, strict=True)) > 500  # o fuzz exercita a régua
    assert _sql(saida, regra, sal) == saida  # idempotente também no texto adversário
    assert not any(privacidade.cpfs_crus(s, regra) for s in saida)


def test_classificacao_das_colunas():
    """Nome > documento > isenta > texto. O que não é reconhecido cai em TEXTO:
    coluna nova entra protegida, em vez de escapar como `razao_social` escapou."""
    for c in ("NR_CPF_CNPJ_FORNECEDOR", "NR_CPF_CANDIDATO", "NM_FORNECEDOR", "NM_FORNECEDOR_RFB",
              "NM_DOADOR_ORIGINARIO", "contraparte", "contraparte_id", "nome_contraparte",
              "fornecedor", "doador", "razao_social", "socios"):
        assert privacidade.regra_da_coluna(c) == REGRA_NOME, c
    for c in ("NR_DOCUMENTO", "NR_DOCUMENTO_DOACAO"):
        assert privacidade.regra_da_coluna(c) == REGRA_DOCUMENTO, c
    for c in ("DS_DESPESA", "DS_RECEITA", "DS_BEM_CANDIDATO", "descricao_antes",
              "descricao_depois", "cnpj", "situacao", "coluna_que_ainda_nao_existe"):
        assert privacidade.regra_da_coluna(c) == REGRA_TEXTO, c
    # chaves e códigos de sistema: SQ_CANDIDATO tem 11 dígitos em boa parte da
    # base real, e 1% deles passa no verificador por acaso
    for c in ("SQ_CANDIDATO", "SQ_DESPESA", "SQ_PRESTADOR_CONTAS", "CD_ELEICAO", "cd_eleicao",
              "sg_ue", "NR_CANDIDATO", "NR_RECIBO_DOACAO", "NR_CNPJ_PRESTADOR_CONTA",
              "DT_DESPESA", "VR_DESPESA_CONTRATADA", "hash_linha"):
        assert privacidade.regra_da_coluna(c) is None, c


def test_selecao_publicavel_cobre_coluna_de_texto_fora_do_padrao_antigo():
    """`fornecedores.razao_social` e uma coluna de texto qualquer saem mascaradas;
    a chave de 11 dígitos e a coluna numérica não são tocadas."""
    con = duckdb.connect()
    con.execute("""
        CREATE TABLE cadastro (cnpj VARCHAR, razao_social VARCHAR, observacao VARCHAR,
                               SQ_CANDIDATO VARCHAR, capital_social DOUBLE)
    """)
    con.execute("INSERT INTO cadastro VALUES (?, ?, ?, ?, ?)",
                [CNPJ, f"FULANO DE TAL {CPF}", f"SOCIO CPF {cpf_formatado(OUTRO)}", CPF, 10.0])
    selecao = privacidade.selecao_publicavel(con, "cadastro", SAL)
    assert con.execute(f"SELECT {selecao} FROM cadastro").fetchall() == [
        (CNPJ, f"FULANO DE TAL {COD}", f"SOCIO CPF {COD_OUTRO}", CPF, 10.0)]


def test_resumo_json_e_mascarado_pela_chave():
    cru = {"novas_despesas": [{"fornecedor": f"FULANO {CPF}", "DS_DESPESA": f"TEL {CELULAR}",
                               "SQ_CANDIDATO": CPF, "valor": 10.0, "cnpj": CNPJ}],
           "arquivos": {"despesas.parquet": f"ab{CPF}cdef0123456789abcde"},  # md5: hex puro
           "versao_codigo": f"ab{CPF}cdef0123456789abcde"}
    assert privacidade.cpfs_crus_no_json(cru) == {"fornecedor": 1}
    limpo = privacidade.pseudonimizar_json(cru, SAL)
    assert limpo["novas_despesas"] == [{"fornecedor": f"FULANO {COD}", "DS_DESPESA": f"TEL {CELULAR}",
                                        "SQ_CANDIDATO": CPF, "valor": 10.0, "cnpj": CNPJ}]
    assert limpo["arquivos"] == cru["arquivos"] and limpo["versao_codigo"] == cru["versao_codigo"]
    assert privacidade.cpfs_crus_no_json(limpo) == {}


def test_trava_acusa_cpf_cru_no_arquivo_e_nao_o_imprime(tmp_path):
    """A trava relê o ARQUIVO: não importa por que o CPF chegou lá. E a mensagem
    só conta — o log da rotina é mais um lugar onde o número não pode aparecer."""
    con = duckdb.connect()
    con.execute("""
        CREATE TABLE t (NM_FORNECEDOR VARCHAR, DS_DESPESA VARCHAR, NR_DOCUMENTO VARCHAR,
                        SQ_CANDIDATO VARCHAR, hash_linha VARCHAR, valor DOUBLE)
    """)
    linhas = [
        (f"FULANO {CPF}", f"CPF {cpf_formatado(OUTRO)}", CPF, CPF, "0" * 32, 1.0),
        # nada disto é CPF cru: código com 11 dígitos, celular em descrição, CNPJ
        (f"BELTRANO {PF_COM_11}", f"TEL {CELULAR} CNPJ {CNPJ_MASCARA}", "5020", SEM_DV,
         H_COM_11, 2.0),
    ]
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?)", linhas)
    sujo, limpo = tmp_path / "sujo.parquet", tmp_path / "limpo.parquet"
    con.execute(f"COPY t TO '{sujo.as_posix()}' (FORMAT PARQUET)")
    selecao = privacidade.selecao_publicavel(con, "t", SAL)
    con.execute(f"COPY (SELECT {selecao} FROM t) TO '{limpo.as_posix()}' (FORMAT PARQUET)")

    assert privacidade.cpfs_crus_no_parquet(con, sujo) == {
        "NM_FORNECEDOR": 1, "DS_DESPESA": 1, "NR_DOCUMENTO": 1, "hash_linha": 1}
    assert privacidade.cpfs_crus_no_parquet(con, limpo) == {}

    resumo = tmp_path / "resumo.json"
    resumo.write_text(json.dumps({"despesas_removidas": [{"fornecedor": f"FULANO {CPF}"}]}),
                      encoding="utf-8")
    privacidade.conferir_publicacao(con, [limpo])
    for arquivos, acusado in (([sujo], "sujo.parquet: NM_FORNECEDOR (1 valores)"),
                              ([limpo, resumo], "resumo.json: fornecedor (1 valores)")):
        with pytest.raises(privacidade.CpfCruNaPublicacao) as erro:
            privacidade.conferir_publicacao(con, arquivos)
        assert acusado in str(erro.value)
        assert CPF not in str(erro.value) and cpf_formatado(OUTRO) not in str(erro.value)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
