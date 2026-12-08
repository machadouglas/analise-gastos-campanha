"""Pseudonimização de CPFs nos dados publicados.

A prestação de contas do TSE traz o CPF completo de doadores e fornecedores
pessoa física (a anonimização `-4` vale para outros arquivos, não para este).
O site nunca exibe o número — e os Parquet públicos também não devem
redistribuí-lo em massa: são cidadãos comuns, não figuras públicas.

Todo CPF vira um código determinístico `pf-` + 16 hex de sha256(sal || cpf).
As junções, contagens e a rede seguem funcionando (mesma pessoa = mesmo
código, estável entre publicações), mas o número não é recuperável sem o sal —
que vive fora do repositório, na variável de ambiente RADAR_SAL_CPF (como o
GH_TOKEN). CNPJs (14 dígitos, com ou sem máscara) são dados públicos de
empresas e ficam intactos, assim como qualquer número mais longo — inclusive o
pontuado: a máscara de CPF colada num grupo à esquerda ('1.234.567.890-12') é o
fim de outro número, e só o verificador válido a faz CPF (medido: as 3
ocorrências de `DS_DESPESA` têm verificador inválido).

O CPF não vem só na coluna dele. Vem EMBUTIDO em texto: a razão social de MEI
é "NOME + CPF" (medido em 19/11/2026: 2.748 CPFs distintos dentro de
`NM_FORNECEDOR`, 100% com dígito verificador válido — e os mesmos em
`NM_FORNECEDOR_RFB`, na `contraparte` da rede e na `razao_social` do cadastro),
e o declarante digita "CPF 123.456.789-01" na descrição da despesa, do bem ou
no número do documento. Por isso a pseudonimização não olha o valor inteiro:
procura o CPF DENTRO do texto e troca só ele, pelo mesmo código que o valor
isolado gera — o resto do nome e da descrição fica como veio.

A régua, por tipo de coluna (`regra_da_coluna`):

- **nome** (CPF/CNPJ da contraparte, `NM_*`, `contraparte`, `razao_social`…):
  toda sequência de exatamente 11 dígitos que não encosta em outro dígito, e
  todo CPF formatado. Em nome, 11 dígitos é CPF na prática — erra-se para o
  lado de mascarar.
- **texto** (descrições e qualquer coluna de texto que não seja código de
  sistema): o CPF com a máscara canônica `ddd.ddd.ddd-dd` sempre; 11 dígitos
  soltos e as variações de pontuação só com dígito verificador válido — ali
  11 dígitos também é celular com DDD, número de nota, linha digitável (medido:
  em `DS_DESPESA`, só 9% das sequências de 11 dígitos passam no verificador).
- **documento** (`NR_DOCUMENTO*`): a regra de texto, mais a regra antiga do
  valor que é INTEIRO 11 dígitos, mascarado sempre (os códigos já publicados
  não podem mudar).
- **isenta** (`SQ_*`, `CD_*`, `NR_*` de sistema, datas, valores): não se toca.
  `SQ_CANDIDATO` tem 11 dígitos em boa parte da base e 1% passa no verificador
  por acaso — mascarar ali quebraria a chave das junções.

Um código `pf-…`/`h-…` já publicado é ÁTOMO: nunca se procura CPF dentro dele
(16 hex contêm, por acaso, 11 dígitos seguidos cercados de letras a–f em ~0,7%
dos códigos — 6.879 linhas de `despesas_atual` na medição; um regex ingênuo os
corromperia a cada reaplicação). É o que torna a operação idempotente, e a
prévia local roda o pipeline por cima de Parquet já pseudonimizados.

Há duas implementações da MESMA régua, de propósito: a expressão SQL
(`sql_pseudonimo`, que a exportação aplica à base inteira) e a de referência em
Python (`pseudonimizar_texto`, com lookaround, que o RE2 do DuckDB não tem).
Os testes as comparam em fuzz, e a trava da exportação (`conferir_publicacao`)
confere o que a primeira escreveu com a segunda — CPF cru no arquivo final
aborta a publicação.
"""

import hashlib
import json
import os
import re
from pathlib import Path

VARIAVEL = "RADAR_SAL_CPF"

REGRA_NOME = "nome"
REGRA_TEXTO = "texto"
REGRA_DOCUMENTO = "documento"

# --- classificação das colunas, pelo nome (sobrevive a colunas novas do TSE
# sem lista manual por tabela). A ordem importa: nome > documento > isenta, e o
# que sobra é TEXTO — coluna nova de texto entra protegida por padrão, em vez de
# escapar como `fornecedores.razao_social` escapou do padrão antigo.
#
# NOME: colunas que carregam CPF/CNPJ da contraparte ou CPF puro, os campos de
# nome (o TSE grava o CPF no nome em MEI e em linhas com o CPF digitado no lugar
# do nome) e tudo que DERIVA de nome: `contraparte` da rede, `nome_contraparte`
# das alteradas, os aliases `fornecedor`/`doador` do resumo, e o cadastro da
# Receita (`razao_social`, `socios`).
_PADRAO_COLUNA_NOME = re.compile(
    r"CPF|contraparte|^NM_|^nome_|^fornecedor$|^doador$|^razao_social$|^socios$",
    re.IGNORECASE)
# DOCUMENTO: o TSE grava em NR_DOCUMENTO/NR_DOCUMENTO_DOACAO o PRÓPRIO CPF da
# contraparte em centenas de linhas (medido em 01/09/2026: 245 recibos de doação
# e 213 documentos de despesa idênticos ao CPF já mascarado na coluna ao lado),
# e o declarante também o digita colado em texto ('CPF12345678901').
_PADRAO_COLUNA_DOCUMENTO = re.compile(r"^NR_DOCUMENTO", re.IGNORECASE)
# ISENTA: sequenciais, códigos, siglas, datas, valores e números de sistema.
_PADRAO_COLUNA_ISENTA = re.compile(r"^(SQ|CD|DT|HH|SG|VR|AA|ANO|ST|TP|QT|NR)_", re.IGNORECASE)

# colunas pessoais do consulta_cand que nada no projeto usa — não se publica
COLUNAS_DESCARTADAS = {"DS_EMAIL", "NR_TITULO_ELEITORAL_CANDIDATO"}

# --- a forma do CPF (compartilhada pelas duas implementações)
_CODIGO = r"pf-[0-9a-f]{16}|h-[0-9a-f]{16}"
_CANONICO = r"[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}"
# a máscara canônica e as variações que aparecem no dado real — todas com DV
# válido quando medidas (19/11/2026): o último separador trocado por '/', '.',
# espaço ou ' - ' ('123.456.789/01', '123.456.789 - 01'), e o hífen final com
# pontos faltando ('123456789-01', '123.456789-01')
_NOVE_HIFEN = r"[0-9]{3}\.?[0-9]{3}\.?[0-9]{3}-"
_FORMATADO = rf"(?:[0-9]{{3}}\.[0-9]{{3}}\.[0-9]{{3}}(?: ?[-/.] ?| )|{_NOVE_HIFEN})[0-9]{{2}}"
# condição NECESSÁRIA de haver candidato: separa, barato, as poucas linhas que
# vão para o caminho lento (CNPJ e número longo não casam: 11 dígitos têm de
# estar delimitados). A última alternativa é o código seguido de dígito: o
# código é átomo, então o que vem colado nele começa uma sequência nova.
_SUSPEITO = (rf"(^|[^0-9])([0-9]{{11}}|{_NOVE_HIFEN}[0-9]{{2}})([^0-9]|$)"
             r"|[0-9]{3}\.[0-9]{3}\.[0-9]{3}|(pf|h)-[0-9a-f]{16}[0-9]")

# marcadores internos da expressão SQL (área de uso privado do Unicode: não
# existem no Windows-1252 dos arquivos do TSE nem em cadastro algum)
_ABRE = chr(0xE000)  # envolve um candidato formatado: vira um token só
_APOS = chr(0xE001)  # logo depois de um código: os dígitos do fim dele não emendam no que segue
_LONGO = chr(0xE002)  # envolve o candidato formatado que é o fim de um número pontuado mais longo

_RE_CODIGO = re.compile(f"({_CODIGO})")
_RE_CPF = re.compile(
    rf"(?<![0-9])(?:(?P<formatado>{_FORMATADO})|(?P<solto>[0-9]{{11}}))(?![0-9])")
_RE_CANONICO = re.compile(_CANONICO)
_RE_11_DIGITOS = re.compile(r"[0-9]{11}")


class CpfCruNaPublicacao(RuntimeError):
    """A trava da exportação achou CPF cru num arquivo que iria ao ar."""


def sal() -> str:
    v = os.environ.get(VARIAVEL, "").strip()
    if not v:
        raise RuntimeError(
            f"defina {VARIAVEL} (sal secreto e ESTÁVEL da pseudonimização de CPF) para "
            "exportar. Sem estabilidade os códigos pf- mudariam a cada publicação e "
            "todos os links de fichas de pessoa física quebrariam."
        )
    return v


def regra_da_coluna(nome: str) -> str | None:
    """A régua de uma coluna publicada (None = isenta; `hash_linha` tem
    tratamento próprio em `sql_hash_publicavel`)."""
    if nome == "hash_linha":
        return None
    if _PADRAO_COLUNA_NOME.search(nome):
        return REGRA_NOME
    if _PADRAO_COLUNA_DOCUMENTO.search(nome):
        return REGRA_DOCUMENTO
    if _PADRAO_COLUNA_ISENTA.search(nome):
        return None
    return REGRA_TEXTO


# --- implementação de referência (Python)

def dv_valido(cpf: str) -> bool:
    """Os dois dígitos verificadores de um CPF de 11 dígitos conferem? Dígitos
    todos iguais ('00000000000') passam na conta e não são CPF de ninguém."""
    if len(set(cpf)) == 1:
        return False
    d = [int(c) for c in cpf]
    dv1 = sum(d[i] * (10 - i) for i in range(9)) * 10 % 11 % 10
    dv2 = sum(d[i] * (11 - i) for i in range(10)) * 10 % 11 % 10
    return dv1 == d[9] and dv2 == d[10]


def codigo(cpf: str, sal_cpf: str) -> str:
    """O código publicado de um CPF (11 dígitos, sem pontuação)."""
    return "pf-" + hashlib.sha256((sal_cpf + cpf).encode("utf-8")).hexdigest()[:16]


def _trocar(texto: str, regra: str, trocar) -> tuple[str, int]:
    """Aplica `trocar(cpf)` a cada CPF que a régua manda mascarar; devolve o
    texto novo e quantos eram. Códigos já publicados são átomos: o texto é
    partido neles e cada pedaço é examinado sozinho."""
    if regra != REGRA_TEXTO and _RE_11_DIGITOS.fullmatch(texto):
        return trocar(texto), 1
    achados = 0
    apos_codigo = False

    def substituir(m: re.Match) -> str:
        nonlocal achados
        if m.group("solto"):
            cpf = m.group("solto")
            mascara = regra == REGRA_NOME or dv_valido(cpf)
        else:
            cpf = re.sub(r"[^0-9]", "", m.group("formatado"))
            # colado num grupo pontuado à esquerda ('1.234.567.890-12') é o fim
            # de um número mais longo: só o verificador válido o faz CPF. O
            # grupo pode ser um código: é no que vira o CPF que estava ali, e a
            # reaplicação tem de decidir igual.
            i = m.start()
            longo = i >= 1 and m.string[i - 1] == "." and (
                m.string[i - 2] in "0123456789" if i >= 2 else apos_codigo)
            mascara = dv_valido(cpf) or (not longo and (
                regra == REGRA_NOME or bool(_RE_CANONICO.fullmatch(m.group("formatado")))))
        if not mascara:
            return m.group(0)
        achados += 1
        return trocar(cpf)

    partes = _RE_CODIGO.split(texto)
    for i in range(0, len(partes), 2):
        apos_codigo = i > 0
        partes[i] = _RE_CPF.sub(substituir, partes[i])
    return "".join(partes), achados


def pseudonimizar_texto(texto: str | None, sal_cpf: str, regra: str = REGRA_NOME) -> str | None:
    """A régua em Python: o que `sql_pseudonimo` tem de devolver para `texto`."""
    if texto is None:
        return None
    return _trocar(texto, regra, lambda cpf: codigo(cpf, sal_cpf))[0]


def cpfs_crus(texto: str | None, regra: str = REGRA_NOME) -> int:
    """Quantos CPFs a régua ainda mascararia em `texto` (0 = publicável)."""
    if not texto:
        return 0
    return _trocar(texto, regra, lambda cpf: "")[1]


# --- a mesma régua como expressão SQL (DuckDB)

def _lit(texto: str) -> str:
    return "'" + texto.replace("'", "''") + "'"


def _sql_dv_valido(d: str) -> str:
    """`dv_valido` sobre uma expressão de 11 dígitos (aritmética sobre ascii)."""
    def soma(n: int) -> str:
        return " + ".join(f"(ascii(substr({d}, {i + 1}, 1)) - 48) * {n + 1 - i}" for i in range(n))
    repetidos = ", ".join(f"'{str(i) * 11}'" for i in range(10))
    return (
        f"({d} NOT IN ({repetidos})"
        f" AND (({soma(9)}) * 10 % 11) % 10 = ascii(substr({d}, 10, 1)) - 48"
        f" AND (({soma(10)}) * 10 % 11) % 10 = ascii(substr({d}, 11, 1)) - 48)"
    )


def sql_pseudonimo(coluna: str, sal_cpf: str, regra: str = REGRA_NOME) -> str:
    """Expressão SQL (DuckDB) que troca pelo código pf-… cada CPF de `coluna` —
    o valor inteiro ou embutido no texto —, segundo a régua `regra`. Qualquer
    outro conteúdo (CNPJ, '-1', '#NULO', o resto do nome) passa intacto.

    O RE2 não tem lookaround, então "11 dígitos que não encostam em outro
    dígito" sai de uma tokenização: o texto é partido em códigos já publicados,
    corridas MÁXIMAS de dígitos e o resto, e só a corrida de exatamente 11 é
    candidata. O CPF formatado é envolvido antes em marcadores e vira um token
    só. A maioria das linhas não chega aqui — `_SUSPEITO` as desvia."""
    def cod(digitos: str) -> str:
        return f"'pf-' || substr(sha256({_lit(sal_cpf)} || {digitos}), 1, 16)"

    # 1. um marcador depois de cada código: o que vem a seguir começa "do zero"
    marcado = f"regexp_replace({coluna}, '({_CODIGO})', '\\1{_APOS}', 'g')"
    # 2. candidatos formatados entre marcadores. Duas passadas: o delimitador é
    # consumido pelo casamento, e dois CPFs separados por UM caractere dividem
    # o mesmo delimitador — a segunda passada pega o que a primeira pulou.
    # Antes, com outro marcador, o candidato colado num grupo pontuado à
    # esquerda ('1.234.567.890-12'): é o fim de um número mais longo, e só o
    # verificador válido o faz CPF. O grupo à esquerda pode ser um código (é no
    # que vira o CPF que estava ali — a reaplicação tem de decidir igual), e o
    # `_LONGO?` é o fecho de um candidato desses já envolto na passada anterior.
    marcas = _ABRE + _LONGO
    fim = f"([^0-9{marcas}]|$)"
    passadas = [(f"((?:[0-9]{_LONGO}?|{_APOS})\\.)({_FORMATADO}){fim}", _LONGO),
                (f"(^|[^0-9{marcas}])({_FORMATADO}){fim}", _ABRE)]
    for delimitado, marca in passadas:
        for _ in range(2):
            marcado = f"regexp_replace({marcado}, '{delimitado}', '\\1{marca}\\2{marca}\\3', 'g')"
    # 3. tokens (a alternância é ordenada: o código inteiro ganha da corrida de
    # dígitos dentro dele; 'p' e 'h' saem sozinhos para o código que começa
    # neles ser tentado desde o início)
    tokens = (f"regexp_extract_all({marcado}, '{_CODIGO}|{_ABRE}[^{_ABRE}]*{_ABRE}"
              f"|{_LONGO}[^{_LONGO}]*{_LONGO}|[0-9]+|[^0-9ph{marcas}]+|[ph{marcas}]')")
    solto = "regexp_full_match(_tk, '[0-9]{11}')"
    if regra != REGRA_NOME:
        solto += f" AND {_sql_dv_valido('_tk')}"
    miolo = "substr(_tk, 2, length(_tk) - 2)"
    # o token entre marcadores só é candidato se o miolo tiver a forma (um
    # marcador que já viesse no texto não pode virar código de coisa nenhuma)
    sem_dv = f"starts_with(_tk, '{_ABRE}')"  # o que se mascara sem conferir o verificador
    if regra != REGRA_NOME:
        sem_dv += f" AND regexp_full_match({miolo}, '{_CANONICO}')"
    formatado = (f"regexp_full_match({miolo}, '{_FORMATADO}')"
                 f" AND (({sem_dv}) OR {_sql_dv_valido('_dg')})")
    por_token = f"""CASE
            WHEN {solto} THEN {cod('_tk')}
            WHEN length(_tk) > 2 AND (starts_with(_tk, '{_ABRE}') OR starts_with(_tk, '{_LONGO}'))
            THEN list_transform(
                [regexp_replace({miolo}, '[^0-9]', '', 'g')],
                lambda _dg: CASE WHEN {formatado} THEN {cod('_dg')} ELSE {miolo} END)[1]
            ELSE _tk END"""
    lento = (f"replace(array_to_string(list_transform({tokens}, lambda _tk: {por_token}), ''), "
             f"'{_APOS}', '')")
    inteiro = "" if regra == REGRA_TEXTO else (
        f"WHEN regexp_full_match({coluna}, '[0-9]{{11}}') THEN {cod(coluna)} ")
    return (f"CASE {inteiro}WHEN regexp_matches({coluna}, '{_SUSPEITO}') THEN {lento} "
            f"ELSE {coluna} END")


def sql_hash_publicavel(coluna: str, sal_cpf: str) -> str:
    """`hash_linha` é md5 do conteúdo cru — CPF incluso. Publicado como está,
    permitiria a quem já conhece um CPF confirmá-lo (recalculando o md5 com os
    demais campos, que são públicos). Na publicação ele vira um código salgado
    `h-…`, estável e ainda utilizável como identidade de linha; só valores com
    cara de md5 cru são tocados (idempotente, como o pf-…)."""
    return (
        f"CASE WHEN regexp_matches({coluna}, '^[0-9a-f]{{32}}$') "
        f"THEN 'h-' || substr(sha256({_lit(sal_cpf)} || {coluna}), 1, 16) "
        f"ELSE {coluna} END"
    )


def _colunas(con, origem: str) -> list[tuple[str, str]]:
    return con.execute(
        """
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_name = ? ORDER BY ordinal_position
        """,
        [origem],
    ).fetchall()


def selecao_publicavel(con, origem: str, sal_cpf: str) -> str:
    """Lista de colunas de `origem` pronta para publicação: CPFs pseudonimizados
    (inteiros ou embutidos em texto), hash de linha salgado, colunas pessoais
    sem uso descartadas, o resto intacto."""
    partes = []
    for c, tipo in _colunas(con, origem):
        if c in COLUNAS_DESCARTADAS:
            continue
        ref = f'"{c}"'
        regra = regra_da_coluna(c) if tipo == "VARCHAR" else None
        if c == "hash_linha":
            partes.append(f"{sql_hash_publicavel(ref, sal_cpf)} AS {ref}")
        elif regra:
            partes.append(f"{sql_pseudonimo(ref, sal_cpf, regra)} AS {ref}")
        else:
            partes.append(ref)
    return ", ".join(partes)


def pseudonimizar_json(valor, sal_cpf: str, chave: str = ""):
    """Aplica a régua a toda string de uma estrutura JSON (o `resumo.json`), pela
    chave que a guarda — a mesma classificação das colunas dos Parquet. É a rede
    de segurança do resumo: um campo novo de texto sai mascarado sem que a
    consulta que o criou precise lembrar disso."""
    if isinstance(valor, dict):
        return {k: v if k in CHAVES_DE_HASH else pseudonimizar_json(v, sal_cpf, k)
                for k, v in valor.items()}
    if isinstance(valor, list):
        return [pseudonimizar_json(v, sal_cpf, chave) for v in valor]
    regra = regra_da_coluna(chave)
    if isinstance(valor, str) and regra:
        return pseudonimizar_texto(valor, sal_cpf, regra)
    return valor


# --- a trava: nada do que vai ao ar pode trazer CPF cru

# chaves do resumo.json cujos valores são md5 de arquivo/código — hex puro, onde
# 11 dígitos seguidos com DV válido aparecem por acaso
CHAVES_DE_HASH = {"arquivos", "versao_codigo"}


def cpfs_crus_no_parquet(con, caminho: Path) -> dict[str, int]:
    """Coluna -> quantos valores distintos de `caminho` ainda trazem CPF cru.

    Lê o ARQUIVO gerado (não a consulta que o gerou) e decide com a
    implementação de referência: o SQL só separa os valores suspeitos."""
    arquivo = _lit(caminho.as_posix())
    colunas = con.execute(f"DESCRIBE SELECT * FROM read_parquet({arquivo})").fetchall()
    alvos = [(c, regra_da_coluna(c)) for c, tipo, *_ in colunas if tipo == "VARCHAR"]
    alvos = [(c, r) for c, r in alvos if r]
    achados: dict[str, int] = {}
    if alvos:
        contagens = con.execute(
            "SELECT " + ", ".join(
                f"COUNT(*) FILTER (WHERE regexp_matches(\"{c}\", '{_SUSPEITO}'))" for c, _ in alvos)
            + f" FROM read_parquet({arquivo})").fetchone()
        for (c, regra), suspeitos in zip(alvos, contagens, strict=True):
            if not suspeitos:
                continue
            valores = con.execute(
                f"SELECT DISTINCT \"{c}\" FROM read_parquet({arquivo}) "
                f"WHERE regexp_matches(\"{c}\", '{_SUSPEITO}')").fetchall()
            crus = sum(1 for (v,) in valores if cpfs_crus(v, regra))
            if crus:
                achados[c] = crus
    if any(c == "hash_linha" for c, *_ in colunas):
        crus = con.execute(
            f"SELECT COUNT(*) FROM read_parquet({arquivo}) "
            "WHERE regexp_full_match(hash_linha, '[0-9a-f]{32}')").fetchone()[0]
        if crus:
            achados["hash_linha"] = crus
    return achados


def cpfs_crus_no_json(valor, chave: str = "") -> dict[str, int]:
    """Chave -> quantas strings de uma estrutura JSON ainda trazem CPF cru."""
    achados: dict[str, int] = {}

    def somar(outros: dict[str, int]) -> None:
        for k, n in outros.items():
            achados[k] = achados.get(k, 0) + n

    if isinstance(valor, dict):
        for k, v in valor.items():
            if k not in CHAVES_DE_HASH:
                somar(cpfs_crus_no_json(v, k))
    elif isinstance(valor, list):
        for v in valor:
            somar(cpfs_crus_no_json(v, chave))
    elif isinstance(valor, str):
        regra = regra_da_coluna(chave)
        if regra and cpfs_crus(valor, regra):
            achados[chave] = 1
    return achados


def conferir_publicacao(con, arquivos: list[Path]) -> None:
    """A trava da exportação: relê cada arquivo gerado e aborta se sobrar CPF
    cru (ou md5 de linha sem sal) em qualquer coluna de texto. Só CONTA — a
    mensagem nunca traz o valor encontrado."""
    problemas = []
    for a in arquivos:
        if a.suffix == ".parquet":
            achados = cpfs_crus_no_parquet(con, a)
        elif a.suffix == ".json":
            achados = cpfs_crus_no_json(json.loads(a.read_text(encoding="utf-8")))
        else:
            continue
        problemas += [f"{a.name}: {c} ({n} valores)" for c, n in achados.items()]
    if problemas:
        raise CpfCruNaPublicacao(
            "CPF cru no que seria publicado — nada pode subir assim: " + "; ".join(problemas))
    print(f"[privacidade] ok: nenhum CPF cru em {len(arquivos)} arquivos")
