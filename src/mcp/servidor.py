"""Servidor MCP público (Streamable HTTP, stateless) sobre os Parquet publicados.

    python -m src.mcp.servidor            # http://localhost:8000/mcp

Variáveis de ambiente (todas opcionais): GH_REPO (repo do release),
MCP_PORTA, MCP_DIR_CACHE, MCP_INTERVALO (s entre verificações do release),
MCP_TIMEOUT (s por consulta), MCP_MAX_SIMULTANEAS (ferramentas curadas),
MCP_MAX_SIMULTANEAS_SQL (fila própria da sql livre), MCP_MAX_SIMULTANEAS_SITE e
MCP_TIMEOUT_SITE (fila da rota do site, src/mcp/api.py), MCP_MEMORIA,
MCP_THREADS, RADAR_GIT_SHA (commit da imagem, para versao_codigo).

Além do protocolo MCP em /mcp, o mesmo processo atende o site em
GET /api/v1/consulta (o SQL das páginas, com fallback para DuckDB-WASM no
navegador quando esta rota não responde) e /saude.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import duckdb
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from src.mcp import api, consultas, dados, esquema, gate

log = logging.getLogger("radar.mcp")

HOST = os.environ.get("MCP_HOST", "0.0.0.0")  # noqa: S104 — container
PORTA = int(os.environ.get("MCP_PORTA", "8000"))
DIR_CACHE = Path(os.environ.get("MCP_DIR_CACHE", "data/mcp"))
INTERVALO = float(os.environ.get("MCP_INTERVALO", "300"))
TIMEOUT = float(os.environ.get("MCP_TIMEOUT", "10"))
MAX_SIMULTANEAS = int(os.environ.get("MCP_MAX_SIMULTANEAS", "8"))
MAX_SIMULTANEAS_SQL = int(os.environ.get("MCP_MAX_SIMULTANEAS_SQL", "4"))
MAX_SIMULTANEAS_SITE = int(os.environ.get("MCP_MAX_SIMULTANEAS_SITE", "8"))
TIMEOUT_SITE = float(os.environ.get("MCP_TIMEOUT_SITE", "5"))
MAX_LINHAS = 500
SITE = "https://radardosgastos.com.br"

SOMENTE_LEITURA = ToolAnnotations(
    read_only_hint=True, idempotent_hint=True, destructive_hint=False, open_world_hint=False
)

# SDK 2.x (MCPServer): o transporte é configurado em streamable_http_app(), em
# criar_app(); aqui só identidade e instructions. O SDK negocia a revisão mais
# recente da especificação que ele implementa (2026-07-28 na 2.1).
mcp = MCPServer(
    name="Radar dos Gastos",
    title="Radar dos Gastos — prestação de contas das Eleições 2026",
    instructions=esquema.instrucoes(),
    website_url=SITE,
)

# O SDK fala em INFO a cada requisição ("Terminating session: …") e, quando uma
# ferramenta falha, grava a MENSAGEM do erro ("Tool 'sql' failed: …") — e a do
# DuckDB cita o trecho da consulta que o cliente mandou. A aplicação não
# registra o que foi perguntado (docs/arquitetura-mcp.md §8): do SDK passam só
# avisos e exceções inesperadas. O cliente continua recebendo o erro inteiro.
logging.getLogger("mcp").setLevel(logging.WARNING)

# preenchidos no boot (ver ciclo_de_vida) ou por usar_banco() nos testes
_servico: dados.Servico | None = None
_executor: dados.Executor | None = None


@functools.cache
def versao_codigo() -> str:
    """Commit da imagem: RADAR_GIT_SHA (build arg) ou SOURCE_COMMIT (o Coolify
    injeta em runtime, mas não como build arg — o deploy de 05/09 saiu
    'desconhecido'); sem os dois, o stamp do pipeline."""
    for nome in ("RADAR_GIT_SHA", "SOURCE_COMMIT"):
        sha = os.environ.get(nome, "").strip()
        if sha and sha != "desconhecido":
            return sha[:12]
    from src import exportar

    return "pipeline-" + exportar.stamp_codigo()[:12]


def usar_banco(banco: dados.Banco, **kw_executor) -> dados.Executor:
    """Liga as ferramentas a um banco já montado (testes e uso embutido)."""
    global _servico, _executor
    servico = dados.Servico(banco.caminho.parent)
    servico.banco = banco
    _servico = servico
    _executor = dados.Executor(servico, timeout=kw_executor.pop("timeout", TIMEOUT),
                               max_simultaneas=kw_executor.pop("max_simultaneas", MAX_SIMULTANEAS),
                               max_simultaneas_sql=kw_executor.pop("max_simultaneas_sql", MAX_SIMULTANEAS_SQL),
                               max_simultaneas_site=kw_executor.pop("max_simultaneas_site", MAX_SIMULTANEAS_SITE),
                               timeout_site=kw_executor.pop("timeout_site", TIMEOUT_SITE),
                               max_linhas=MAX_LINHAS, **kw_executor)
    return _executor


def executor() -> dados.Executor:
    if _executor is None:
        raise ToolError("o servidor ainda está carregando os dados — tente de novo em instantes")
    return _executor


# O que cada marca de nota mede, em texto: o modelo lê o booleano junto da
# definição e descreve o fato, em vez de repetir um rótulo. Espelha as
# condições de consultas.py (que por sua vez vêm de src/analises.py).
CRITERIOS_DAS_NOTAS = {
    "nota_sem_numero": "documento declarado como fiscal cujo campo de número não tem "
                       "nenhum dígito (ex.: 'SN') — a nota é afirmada mas não localizável",
    "valor_repetido": f"o mesmo fornecedor aparece com o mesmo valor exato em "
                      f"{consultas.MINIMO_NOTAS_VALOR_REPETIDO} ou mais notas distintas "
                      "deste candidato",
    "mesmo_numero_em_outro_candidato": "o mesmo fornecedor declarou este número de "
                                       "documento para outro candidato (numeração de nota "
                                       "é sequencial por emitente); exclui impulsionamento, "
                                       "em que o número é digitado à mão",
}


def _resposta(dados_: dict[str, Any]) -> dict[str, Any]:
    banco = executor().banco
    return {
        "versao_dado": banco.versao_dado,
        "publicado_em": banco.publicado_em,
        "versao_codigo": versao_codigo(),
        **dados_,
    }


async def _linhas(sql: str, tabelas: tuple[str, ...] = (), **kw) -> list[dict] | None:
    r = await executor().consultar_opcional(sql, tabelas, **kw)
    return None if r is None else r.linhas


def _erro_de_consulta(e: Exception) -> ToolError:
    if isinstance(e, gate.ConsultaRecusada):
        return ToolError(f"consulta recusada: {e}")
    if isinstance(e, dados.TempoEsgotado | dados.Ocupado | dados.ResultadoLargo):
        return ToolError(str(e))
    if isinstance(e, duckdb.Error):
        return ToolError(
            f"erro do DuckDB: {e}\n\nConfira nomes de tabelas/colunas no recurso radar://esquema "
            "e prefira as tabelas prontas (despesas_atual, receitas_atual, indicadores, rede)."
        )
    return ToolError(f"erro inesperado: {e}")


# --------------------------------------------------------------------------- #
# ferramentas
# --------------------------------------------------------------------------- #

@mcp.tool(annotations=SOMENTE_LEITURA)
async def buscar_candidato(nome: str, uf: str | None = None, cargo: str | None = None,
                           partido: str | None = None, limite: int = 20) -> dict[str, Any]:
    """Localiza candidaturas por nome (parcial, tolerante a conectivos) ou número
    de urna, com filtros opcionais de UF, cargo (parcial: 'governador') e partido
    (sigla). Devolve sq_candidato — a chave das demais ferramentas — e os totais
    já declarados. Inclui quem registrou candidatura e ainda não movimentou nada."""
    if not (nome or "").strip():
        raise ToolError("informe um nome (parcial) ou o número de urna")
    sql = consultas.sql_buscar_candidato(nome, uf, cargo, partido, min(max(int(limite), 1), 100))
    try:
        linhas = await _linhas(sql, ("candidatos", "indicadores"))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("tabela de candidatos ainda não publicada nesta versão do dado")
    return _resposta({"candidatos": linhas, "n": len(linhas)})


@mcp.tool(annotations=SOMENTE_LEITURA)
async def ficha_candidato(sq_candidato: str) -> dict[str, Any]:
    """A ficha completa de um candidato, como no site: scorecard (indicadores),
    métricas acima do p95 do grupo (mesmo cargo e UF) com mediana e p95 ao lado,
    composição do gasto e da receita, maiores fornecedores e doadores, doadores
    que também são fornecedores (sem o repasse de plataforma de vaquinha, que é
    assim por construção), declarações removidas e corrigidas, notas com as
    características descritas em `criterios_das_notas` e o patrimônio declarado.
    Use buscar_candidato para obter o sq_candidato.

    Os campos são medidas, não veredito: descreva o valor, a régua e o grupo."""
    sq = (sq_candidato or "").strip()
    if not sq.isdigit():
        raise ToolError("sq_candidato é o código numérico do TSE (obtenha com buscar_candidato)")
    ex = executor()
    sqls = consultas.sql_ficha_candidato(sq, ex.tem_tabela("fornecedores"))
    tabelas_de = {
        "registro": ("candidatos",), "bens": ("bens",), "serie": ("serie_diaria",),
        "dinheiro_que_volta": ("rede", "receitas_atual"), "sinais": ("indicadores", "benchmark_indicadores"),
        "comparacao": ("benchmark_indicadores",),
        "removidas": ("despesas_removidas",), "receitas_removidas": ("receitas_removidas",),
        "corrigidas_despesas": ("despesas_alteradas",), "corrigidas_receitas": ("receitas_alteradas",),
    }
    try:
        chaves = list(sqls)
        resultados = await asyncio.gather(
            *(_linhas(sqls[k], tabelas_de.get(k, ())) for k in chaves))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    r = dict(zip(chaves, resultados, strict=True))
    indicadores = (r["indicadores"] or [None])[0]
    registro = (r["registro"] or [None])[0]
    if registro and registro.get("nome") is None:
        registro = None  # ANY_VALUE sobre zero linhas devolve uma linha só de nulos
    if not indicadores and not registro:
        raise ToolError(f"nenhum candidato com sq_candidato {sq}")
    comparacao: dict[str, dict] = {}
    for faixa in r["comparacao"] or []:
        # o grupo local (UF) vale mais que o nacional; o SQL ordena o local antes
        comparacao.setdefault(faixa["metrica"], faixa)
    bens = r["bens"] or []
    return _resposta({
        "sq_candidato": sq,
        "registro": registro,
        "sem_movimento": indicadores is None,
        "indicadores": indicadores,
        "sinais_fora_da_curva": r["sinais"] or [],
        "grupo_de_comparacao": comparacao,
        "gasto_por_categoria": r["categorias"] or [],
        "receita_por_origem": r["origens_receita"] or [],
        "maiores_fornecedores": r["fornecedores"] or [],
        "maiores_doadores": r["doadores"] or [],
        "dinheiro_que_volta": r["dinheiro_que_volta"] or [],
        "declaracoes_removidas": r["removidas"],
        "receitas_removidas": r["receitas_removidas"],
        "declaracoes_corrigidas": r["corrigidas_despesas"],
        "receitas_corrigidas": r["corrigidas_receitas"],
        "notas_marcadas": r["notas_marcadas"] or [],
        "criterios_das_notas": CRITERIOS_DAS_NOTAS,
        "patrimonio_declarado": {"total": round(sum(b["valor"] or 0 for b in bens), 2), "bens": bens}
        if bens else None,
        "serie_diaria": r["serie"] or [],
        "ressalvas": [
            "Dados declaratórios e prestação em aberto: indícios, não prova.",
            f"Razão gasto÷arrecadado só entra na lista acima de {consultas.MARGEM_GASTO_ACIMA}× "
            "(descompasso de calendário não conta).",
            "Estar acima do p95 é, por construção, a situação de 5% do grupo — é posição "
            "na distribuição, não classificação de irregularidade.",
            "votos, resultado e custo_por_voto (em indicadores) usam o voto nominal do 1º "
            "turno; NULL = eleição ainda não totalizada, candidato fora da urna ou zero voto.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def ficha_fornecedor(id: str) -> dict[str, Any]:  # noqa: A002 — nome da API pública
    """A ficha de um fornecedor/doador pelo CNPJ (14 dígitos) ou pelo código
    'pf-…' de pessoa física (o CPF não é publicado): quem ele atende, quanto
    recebeu, cadastro na Receita (abertura, situação, sócios), quanto doou
    (com a doação direta separada do repasse de vaquinha), notas com as
    características descritas em `criterios_das_notas`, declarações removidas e
    corrigidas. Use buscar_fornecedor quando tiver só o nome.

    Atender muitos candidatos é o negócio de gráficas, produtoras e agências:
    o número é fato sobre a empresa, não indício por si."""
    id_ = consultas.limpar_id(id)
    if not id_:
        raise ToolError("informe um CNPJ com 14 dígitos ou um código pf-… de pessoa física")
    ex = executor()
    sqls = consultas.sql_ficha_fornecedor(id_, ex.tem_tabela("norma_documento"))
    tabelas_de = {"cadastro_rfb": ("fornecedores",), "removidas": ("despesas_removidas",),
                  "corrigidas_despesas": ("despesas_alteradas",)}
    try:
        chaves = list(sqls)
        resultados = await asyncio.gather(
            *(_linhas(sqls[k], tabelas_de.get(k, ())) for k in chaves))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    r = dict(zip(chaves, resultados, strict=True))
    perfil = (r["perfil"] or [None])[0]
    doador = (r["como_doador"] or [None])[0]
    if not (perfil and perfil.get("itens")) and not (doador and doador.get("candidatos")):
        raise ToolError(f"nenhuma despesa ou doação com a contraparte {id_}")
    cadastro = (r["cadastro_rfb"] or [None])[0]
    return _resposta({
        "id": id_,
        "tipo_id": "cnpj" if id_.isdigit() else "pessoa_fisica_pseudonimizada",
        "perfil": perfil,
        "cadastro_rfb": cadastro,
        "cnpj_nao_encontrado_na_base_publica": bool(
            cadastro and cadastro.get("situacao") == "NAO ENCONTRADO NA BASE PUBLICA"),
        "como_doador": doador,
        "numeros_de_nota_repetidos_entre_candidatos": r["numeros_repetidos"] or [],
        "criterios_das_notas": CRITERIOS_DAS_NOTAS,
        "candidatos_atendidos": r["candidatos"] or [],
        "gasto_por_categoria": r["categorias"] or [],
        "maiores_notas": r["notas"] or [],
        "doacoes": r["doacoes"] or [],
        "declaracoes_removidas": r["removidas"],
        "declaracoes_corrigidas": r["corrigidas_despesas"],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def ficha_partido(sigla: str, uf: str | None = None) -> dict[str, Any]:
    """A ficha de um partido (sigla, opcionalmente numa UF): totais, dinheiro
    público, doadores originários, fornecedores compartilhados entre candidatos
    do partido, maiores candidatos, a cota do Fundo Eleitoral por gênero e
    cor/raça (termômetro: mede só o que chegou a candidato) e o custo por voto
    agregado da sigla, no total e por cargo."""
    sigla = (sigla or "").strip()
    if not sigla or len(sigla) > 30:
        raise ToolError("informe a sigla do partido")
    sqls = consultas.sql_ficha_partido(sigla, uf)
    tabelas_de = {"doadores_originarios": ("rede",), "cota_fefc": ("cota_fefc",),
                  "custo_por_voto": ("indicadores",), "custo_por_voto_por_cargo": ("indicadores",)}
    try:
        chaves = list(sqls)
        resultados = await asyncio.gather(
            *(_linhas(sqls[k], tabelas_de.get(k, ())) for k in chaves))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    r = dict(zip(chaves, resultados, strict=True))
    kpis = (r["kpis"] or [None])[0]
    if not kpis or not kpis.get("candidatos_com_movimento"):
        raise ToolError(f"nenhum movimento declarado para o partido {sigla.upper()}"
                        + (f" em {uf.upper()}" if uf else ""))
    cota = (r["cota_fefc"] or [None])[0]
    return _resposta({
        "partido": sigla.upper(), "uf": (uf or "").upper() or None,
        "totais": kpis,
        "receita_por_origem": r["origens_receita"] or [],
        "doadores_originarios": r["doadores_originarios"] or [],
        "fornecedores_compartilhados": r["fornecedores_compartilhados"] or [],
        "maiores_candidatos": r["candidatos"] or [],
        "cota_fefc": cota,
        "custo_por_voto": {
            "partido": (r["custo_por_voto"] or [None])[0],
            "por_cargo": r["custo_por_voto_por_cargo"] or [],
        },
        "ressalvas": [
            "cota_fefc é termômetro, não a conta oficial: a lei mede o total aplicado pelo "
            "partido (inclui gasto direto do diretório) e a prestação está aberta. Piso legal: "
            "30% para mulheres; proporcional às candidaturas negras (pretas + pardas).",
            "custo_por_voto do partido é AGREGADO (soma do contratado ÷ soma dos votos do 1º "
            "turno entre as candidaturas da sigla com voto), não a média dos custos "
            "individuais; as parcelas repartem esse custo na proporção da receita. NULL = "
            "nenhuma candidatura da sigla com voto totalizado.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def fora_da_curva(sinal: str | None = None, uf: str | None = None,
                        cargo: str | None = None, partido: str | None = None,
                        limite: int = 20) -> dict[str, Any]:
    """Candidatos com métricas estritamente acima do p95 do próprio grupo de
    comparação (mesmo cargo e UF; nacional quando o grupo local não existe).
    `sinal` filtra por métrica: total_contratado, razao_gasto_receita,
    pct_maior_fornecedor, pct_sem_nota, pct_pessoa_fisica. Cada linha vem com
    valor, mediana, p95 e tamanho do grupo.

    É um corte estatístico, não uma triagem de irregularidade: o p95 seleciona
    5% de qualquer grupo por definição, e nada aqui foi calibrado contra casos
    julgados. Relate a medida contra a régua, não como conclusão."""
    if sinal and sinal not in consultas.SINAIS:
        raise ToolError(f"sinal desconhecido: {sinal}. Use um de {', '.join(consultas.SINAIS)}")
    sql = consultas.sql_fora_da_curva(sinal, uf, cargo, partido, min(max(int(limite), 1), 100))
    try:
        linhas = await _linhas(sql, ("indicadores", "benchmark_indicadores"))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("benchmark ainda não publicado nesta versão do dado")
    for cand in linhas:
        cand["sinais"] = consultas.desmontar_sinais(cand.pop("sinais", ""))
    return _resposta({
        "sinal": sinal, "candidatos": linhas, "n": len(linhas),
        "regua": "métrica > p95 do grupo cargo×UF (BR-TODAS se o grupo local não existe); "
                 f"razão gasto÷arrecadado só acima de {consultas.MARGEM_GASTO_ACIMA}×",
        "ressalvas": [
            "O p95 marca 5% do grupo por construção: estar na lista é a definição do "
            "corte, não um achado.",
            "Gastar muito é legal; a métrica não distingue campanha grande de "
            "irregularidade, e a prestação está em aberto.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def declaracoes_removidas(tipo: str = "despesa", uf: str | None = None,
                                cargo: str | None = None, partido: str | None = None,
                                sq_candidato: str | None = None, limite: int = 50) -> dict[str, Any]:
    """Declarações que estavam na prestação de contas, sumiram e NÃO voltaram
    de outra forma — já sem os dois falsos positivos (retransmissão renumerada
    pelo TSE e retificação de um campo). `tipo` = 'despesa' ou 'receita'."""
    if tipo not in ("despesa", "receita"):
        raise ToolError("tipo deve ser 'despesa' ou 'receita'")
    tabela = "receitas_removidas" if tipo == "receita" else "despesas_removidas"
    sql = consultas.sql_declaracoes_removidas(tipo, uf, cargo, partido, sq_candidato,
                                              min(max(int(limite), 1), MAX_LINHAS))
    try:
        linhas = await _linhas(sql, (tabela,))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("tabela de removidas ainda não publicada nesta versão do dado")
    return _resposta({
        "tipo": tipo, "declaracoes": linhas, "n": len(linhas),
        # soma SÓ do que foi listado (o `limite` corta a lista)
        "valor_listado": round(sum(d.get("valor") or 0 for d in linhas), 2),
        "o_que_esta_medido": "conteúdo que esteve declarado numa extração, não está na mais "
                             "recente e não reapareceu corrigido nem renumerado",
        "ressalvas": [
            "Sair da prestação não é confissão nem prova de ocultação: a prestação está "
            "em aberto e o próprio candidato corrige o que declarou.",
            "O pareamento erra para o lado de 'corrigida' de propósito — o que sobra aqui "
            "é o que não achou sucessora, e ainda assim pode ter explicação trivial.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def fornecedores_compartilhados(uf: str | None = None, cargo: str | None = None,
                                      partido: str | None = None, minimo_candidatos: int = 2,
                                      limite: int = 30) -> dict[str, Any]:
    """Fornecedores identificados que atendem N ou mais candidatos no recorte.

    Atender vários candidatos é o normal de gráficas, produtoras, agências e
    fornecedores contratados pelo diretório do partido. O número de candidatos
    é um fato sobre o fornecedor; o que ele significa depende do ramo e do
    recorte — confira com ficha_fornecedor antes de descrever qualquer coisa."""
    sql = consultas.sql_fornecedores_compartilhados(
        uf, cargo, partido, max(int(minimo_candidatos), 2), min(max(int(limite), 1), 200))
    try:
        linhas = await _linhas(sql)
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    return _resposta({
        "fornecedores": linhas or [], "n": len(linhas or []),
        "ressalvas": [
            "Compartilhar fornecedor é comum e frequentemente banal, sobretudo entre "
            "candidatos do mesmo partido e da mesma cidade.",
            "Plataformas de anúncio, pagamento e vaquinha aparecem no topo por atender "
            "quase todo mundo — são infraestrutura, não vínculo.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def sem_nota(uf: str | None = None, cargo: str | None = None,
                   partido: str | None = None, limite: int = 30) -> dict[str, Any]:
    """Candidatos com mais gasto declarado SEM documento fiscal onde a nota é a
    norma (fornecedor PJ, categoria em que a maioria emite nota) — a régua do
    indicador valor_sem_nota, com o p95 do grupo ao lado.

    Mede a FORMA do documento declarado, não a existência da despesa nem a
    obrigação legal de emitir nota naquele caso."""
    sql = consultas.sql_sem_nota(uf, cargo, partido, min(max(int(limite), 1), 200))
    try:
        linhas = await _linhas(sql, ("indicadores",))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    return _resposta({
        "candidatos": linhas or [], "n": len(linhas or []),
        "o_que_esta_medido": "valor declarado com documento não fiscal, só entre fornecedores "
                             "PJ e só nas categorias em que a nota é a norma (norma_documento)",
        "ressalvas": [
            "Categorias inteiras não emitem nota por praxe (militância, impulsionamento) e "
            "por isso ficam fora da conta — sem esse filtro o indicador pegaria metade do "
            "dinheiro do país.",
            "Documento não fiscal declarado não é o mesmo que despesa sem comprovação.",
        ],
    })


RESSALVAS_CUSTO_POR_VOTO = [
    "O denominador é o voto nominal do 1º TURNO — o único que todo candidato disputou. "
    "Quem foi ao 2º turno tem o gasto das semanas extras no numerador; votos_2t fica "
    "ao lado para quem preferir outra régua.",
    "custo_publico_por_voto, custo_proprio_por_voto e custo_terceiros_por_voto repartem o "
    "custo por voto na proporção da receita declarada (Fundo Eleitoral + Fundo Partidário; "
    "bolso do candidato; doações de terceiros) — somam o custo total. Assume dinheiro "
    "fungível: não há como saber qual real pagou qual nota. NULL sem receita declarada.",
    "Candidato sem linha (custo NULL) não chegou à urna, teve zero voto ou pertence a uma "
    "eleição ainda não totalizada — a presidencial vem num arquivo à parte e chega depois.",
    "Custo alto ou baixo é o tamanho da campanha diante do resultado, não irregularidade: "
    "compare com a mediana e o p95 do grupo (mesmo cargo e UF) que vêm na linha.",
]


@mcp.tool(annotations=SOMENTE_LEITURA)
async def custo_por_voto(uf: str | None = None, cargo: str | None = None,
                         partido: str | None = None, ordem: str = "maior_custo",
                         so_eleitos: bool = False, limite: int = 30) -> dict[str, Any]:
    """Quanto cada candidato declarou ter contratado por voto recebido no 1º
    turno, com a parcela de dinheiro público e de recursos próprios por voto,
    o resultado (eleito, suplente, não eleito, 2º turno) e a mediana e o p95
    do grupo de comparação (mesmo cargo e UF) ao lado. `ordem`: maior_custo
    (padrão), menor_custo, mais_votos ou maior_gasto; `so_eleitos` restringe a
    quem foi eleito. Para correlações livres (custo × partido, × fundo, × bens),
    as mesmas colunas estão em `indicadores` e `votos` pela ferramenta sql.

    Mede a razão entre dois fatos declarados/apurados; não classifica nada."""
    if ordem not in consultas.ORDENS_CUSTO_POR_VOTO:
        raise ToolError(f"ordem deve ser uma de: {', '.join(consultas.ORDENS_CUSTO_POR_VOTO)}")
    sql = consultas.sql_custo_por_voto(
        uf, cargo, partido, ordem, bool(so_eleitos), min(max(int(limite), 1), 200))
    try:
        linhas = await _linhas(sql, ("indicadores",))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    return _resposta({
        "candidatos": linhas or [], "n": len(linhas or []),
        "o_que_esta_medido": "total contratado ÷ votos nominais do 1º turno (custo_por_voto), "
                             "repartido na proporção da receita em parcela pública, própria e "
                             "de terceiros",
        "ressalvas": RESSALVAS_CUSTO_POR_VOTO,
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def gastos_por_categoria(uf: str | None = None, cargo: str | None = None,
                               partido: str | None = None, categoria: str | None = None,
                               limite: int = 30) -> dict[str, Any]:
    """Total gasto por tipo de despesa (categoria oficial do TSE) no recorte,
    com a mediana nacional do preço por nota como régua. `categoria` filtra
    por texto parcial ('carro de som', 'impulsionamento')."""
    sql = consultas.sql_gastos_por_categoria(uf, cargo, partido, categoria,
                                             min(max(int(limite), 1), 200))
    try:
        linhas = await _linhas(sql, ("despesas_atual", "benchmark_precos"))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("despesas_atual/benchmark_precos ainda não publicados nesta versão do dado")
    return _resposta({"categorias": linhas, "n": len(linhas)})


@mcp.tool(annotations=SOMENTE_LEITURA)
async def visao_geral() -> dict[str, Any]:
    """Panorama do dia: totais nacionais, o que mudou desde a última extração
    (removidas, corrigidas, novas), série dos últimos dias, maiores candidatos
    e a data do dado. Comece por aqui para saber "como está" antes de aprofundar."""
    banco = executor().banco
    r = banco.resumo
    return _resposta({
        "primeira_extracao": r.get("primeira_extracao"),
        "totais": r.get("totais"),
        "mudancas_desde_a_ultima_extracao": r.get("mudancas"),
        "serie_nacional_ultimos_dias": (r.get("serie_nacional") or [])[-7:],
        "maiores_candidatos": (r.get("top_candidatos") or [])[:10],
        "fora_da_curva_destaques": (r.get("fora_da_curva") or [])[:10],
        "votacao": r.get("votacao"),
        "custo_por_voto_nacional": (r.get("custo_por_voto") or {}).get("nacional"),
        "tabelas_disponiveis": banco.tabelas,
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def notas_fora_do_preco(uf: str | None = None, cargo: str | None = None,
                              partido: str | None = None, sq_candidato: str | None = None,
                              categoria: str | None = None, limite: int = 30) -> dict[str, Any]:
    """Notas cujo valor está acima do p95 do preço da MESMA categoria de gasto
    (benchmark_precos), com mediana, p95 e tamanho do grupo ao lado. A unidade
    é a nota (itens de mesma SQ_DESPESA somados), a mesma que gerou os
    percentis. Exige ao menos um recorte (uf, cargo, partido, sq_candidato ou
    categoria). Preço acima do p95 é posição na distribuição da categoria, não
    veredito: categorias misturam serviços muito diferentes de tamanho."""
    if not any((uf, cargo, partido, sq_candidato, categoria)):
        raise ToolError("informe ao menos um recorte: uf, cargo, partido, sq_candidato ou categoria")
    sql_ = consultas.sql_notas_fora_do_preco(uf, cargo, partido, sq_candidato, categoria,
                                             min(max(int(limite), 1), 200))
    try:
        linhas = await _linhas(sql_, ("despesas_atual", "benchmark_precos"))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("despesas_atual/benchmark_precos ainda não publicados nesta versão do dado")
    return _resposta({
        "notas": linhas, "n": len(linhas),
        "o_que_esta_medido": (
            "valor da nota comparado ao p95 das notas da mesma DS_ORIGEM_DESPESA na UF "
            "(nacional quando a UF não tem grupo); mínimo de "
            f"{consultas.MIN_NOTAS_BENCHMARK_PRECO} notas por grupo"),
        "ressalvas": [
            "Uma categoria do TSE agrupa serviços de tamanhos muito diferentes: a nota mais "
            "cara da categoria pode ser só a contratação maior, não um preço fora do lugar.",
            "Por construção, 5% das notas de qualquer categoria ficam acima do p95.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def candidatos_conectados(sq_candidato: str, niveis: int = 2,
                                tipos: str | None = None,
                                max_candidatos_por_contraparte: int | None = None,
                                limite: int = 50) -> dict[str, Any]:
    """Quem se liga a um candidato por contrapartes compartilhadas: nível 1 são
    os que usam os MESMOS fornecedores/doadores; níveis seguintes seguem a
    cadeia (máximo 3). Cada candidato aparece uma vez, no nível mais curto, com
    `por_meio_de` — a contraparte que fez a ponte. `tipos` filtra as arestas
    ('despesa', 'doacao', 'doacao_originaria', separados por vírgula).

    Contrapartes que atendem mais de `max_candidatos_por_contraparte`
    candidatos são tratadas como infraestrutura (plataformas de anúncio,
    pagamento e vaquinha), não geram ligação e vão listadas em
    `contrapartes_ignoradas`; sem esse corte o nível 1 já alcança ~40% do país
    por causa de uma única plataforma. Suba o teto para enxergar através delas,
    ciente de que o resultado passa a ser "usa a mesma plataforma". Dividir
    fornecedor é comum e frequentemente banal (a gráfica do bairro, o fornecedor
    do partido) — a lista mostra por onde a ligação passa para poder ser
    conferida, não afirma combinação."""
    sq = (sq_candidato or "").strip()
    if not sq.isdigit():
        raise ToolError("sq_candidato é o código numérico do TSE (obtenha com buscar_candidato)")
    escolhidos = tuple(t.strip() for t in (tipos or "").split(",") if t.strip())
    invalidos = [t for t in escolhidos if t not in consultas.TIPOS_REDE]
    if invalidos:
        raise ToolError(f"tipo desconhecido: {', '.join(invalidos)}. "
                        f"Use um de {', '.join(consultas.TIPOS_REDE)}")
    usados = escolhidos or consultas.TIPOS_REDE
    n = max(1, min(int(niveis), consultas.MAX_NIVEIS_CONEXAO))
    maximo = (consultas.MAX_CANDIDATOS_CONTRAPARTE_COMUM
              if max_candidatos_por_contraparte is None
              else min(max(int(max_candidatos_por_contraparte), 1), 5000))
    try:
        conectados, ignoradas = await asyncio.gather(
            _linhas(consultas.sql_candidatos_conectados(
                sq, n, usados, maximo, min(max(int(limite), 1), 200)), ("rede",)),
            _linhas(consultas.sql_contrapartes_ignoradas(usados, maximo), ("rede",)))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if conectados is None:
        raise ToolError("tabela rede ainda não publicada nesta versão do dado")
    return _resposta({
        "sq_candidato": sq, "niveis": n, "tipos": list(usados),
        "conectados": conectados, "n": len(conectados),
        "contrapartes_ignoradas": ignoradas or [],
        "criterio_do_corte": (
            f"contraparte com mais de {maximo} candidatos é tratada como infraestrutura "
            "e não gera ligação"),
        "ressalvas": [
            "Compartilhar fornecedor é comum: gráficas, produtoras e fornecedores de "
            "partido atendem muitos candidatos por atividade normal.",
            "Do nível 2 em diante a ligação é indireta — confira `por_meio_de` antes de "
            "descrever qualquer proximidade entre as campanhas.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def buscar_fornecedor(nome: str, uf: str | None = None,
                            limite: int = 20) -> dict[str, Any]:
    """Localiza uma contraparte por nome (parcial) ou CNPJ e devolve o `id` que
    ficha_fornecedor consome, com quantos candidatos atende e quanto movimentou.
    Procura nos dois papéis: quem recebeu despesa e quem doou."""
    if not (nome or "").strip():
        raise ToolError("informe um nome (parcial) ou o CNPJ")
    sql_ = consultas.sql_buscar_fornecedor(nome, uf, min(max(int(limite), 1), 100))
    try:
        linhas = await _linhas(sql_, ("despesas_atual", "receitas_atual"))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError("despesas_atual/receitas_atual ainda não publicados nesta versão do dado")
    return _resposta({"contrapartes": linhas, "n": len(linhas)})


@mcp.tool(annotations=SOMENTE_LEITURA)
async def fornecedores_por_cadastro(uf: str | None = None, cargo: str | None = None,
                                    partido: str | None = None, situacao: str | None = None,
                                    aberto_apos: str | None = None,
                                    limite: int = 30) -> dict[str, Any]:
    """Fornecedores do recorte cruzados com o cadastro da Receita Federal:
    situação cadastral (e a anterior, quando mudou), data de abertura, porte,
    MEI, capital social, CNAE e município. `situacao` filtra por texto parcial
    ('ATIVA', 'BAIXADA', 'INAPTA', 'SUSPENSA'); `aberto_apos` por data ISO
    ('2025-10-01' = aberta às vésperas da eleição).

    O cadastro é preenchido aos poucos (limite diário de consultas), então a
    resposta traz `cobertura`: quantos CNPJs do recorte já foram consultados.
    Sem esse denominador, "poucas empresas baixadas" se confunde com "poucas
    empresas verificadas". Situação cadastral é um fato sobre a empresa hoje,
    não sobre a despesa: uma empresa pode ter sido baixada depois de prestar
    o serviço, e a data da consulta (`dt_consulta`) diz quando foi vista."""
    ex = executor()
    if not ex.tem_tabela("fornecedores"):
        raise ToolError("cadastro de fornecedores ainda não publicado nesta versão do dado")
    try:
        linhas, cobertura = await asyncio.gather(
            _linhas(consultas.sql_fornecedores_por_cadastro(
                uf, cargo, partido, situacao, aberto_apos,
                min(max(int(limite), 1), 200)), ("fornecedores",)),
            _linhas(consultas.sql_cobertura_do_cadastro(uf, cargo, partido), ("fornecedores",)))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    return _resposta({
        "fornecedores": linhas or [], "n": len(linhas or []),
        "cobertura": (cobertura or [None])[0],
        "ressalvas": [
            "A cobertura é parcial e cresce a cada dia: a ausência de um CNPJ na lista pode "
            "significar apenas que ele ainda não foi consultado.",
            "Situação cadastral é de hoje, não da data da despesa; `dt_consulta` diz quando "
            "o cadastro foi visto.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def novidades(tipo: str = "despesa", desde: str | None = None, uf: str | None = None,
                    cargo: str | None = None, partido: str | None = None,
                    sq_candidato: str | None = None, limite: int = 30) -> dict[str, Any]:
    """O que ENTROU na prestação de contas (o contrário de
    declaracoes_removidas): declarações cuja primeira aparição é da extração
    `desde` (data ISO) em diante. Sem `desde`, só as da extração mais recente.
    `tipo` = 'despesa' ou 'receita'. Traz os totais do recorte inteiro em
    `resumo`, além da lista cortada por `limite`.

    Declarar tarde é o normal: a prestação é incremental e corre até o prazo
    legal. O que a ferramenta mostra é o ritmo, não uma falta."""
    if tipo not in ("despesa", "receita"):
        raise ToolError("tipo deve ser 'despesa' ou 'receita'")
    tabela = "receitas_atual" if tipo == "receita" else "despesas_atual"
    try:
        linhas, resumo_ = await asyncio.gather(
            _linhas(consultas.sql_novidades(tipo, desde, uf, cargo, partido, sq_candidato,
                                            min(max(int(limite), 1), MAX_LINHAS)), (tabela,)),
            _linhas(consultas.sql_resumo_das_novidades(tipo, desde, uf, cargo, partido,
                                                       sq_candidato), (tabela,)))
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    if linhas is None:
        raise ToolError(f"{tabela} ainda não publicada nesta versão do dado")
    return _resposta({
        "tipo": tipo, "desde": desde, "declaracoes": linhas, "n": len(linhas),
        "resumo": (resumo_ or [None])[0],
        "o_que_esta_medido": "dt_primeira_extracao: a extração em que o conteúdo apareceu "
                             "pela primeira vez, não a data declarada do fato",
        "ressalvas": [
            "A prestação é incremental: declarar em cima do prazo é comum e não é indício.",
            "A data de entrada é a da EXTRAÇÃO; a data do fato está no campo `data` e pode "
            "ser bem anterior.",
        ],
    })


@mcp.tool(annotations=SOMENTE_LEITURA)
async def sql(consulta: str, limite: int = MAX_LINHAS) -> dict[str, Any]:
    """Consulta livre em SQL (dialeto DuckDB) sobre todas as tabelas publicadas
    — só leitura, um statement, até 500 linhas e 100 colunas, texto cortado em
    2.000 caracteres por célula, tempo limitado (10 s por padrão). O esquema está nas
    instruções do servidor e no recurso radar://esquema. Prefira despesas_atual
    e receitas_atual (extração mais recente, coluna `valor` pronta) e as views
    despesas_removidas/receitas_removidas para remoções. Erros voltam com a
    mensagem do DuckDB para você corrigir e tentar de novo."""
    try:
        texto = gate.validar_leitura(consulta)
        r = await executor().consultar(texto, max_linhas=min(max(int(limite), 1), MAX_LINHAS),
                                       fila="sql")
    except Exception as e:  # noqa: BLE001
        raise _erro_de_consulta(e) from None
    saida = r.como_dict()
    if r.truncado:
        saida["aviso"] = ("resultado cortado no teto de linhas/bytes — agregue, filtre por "
                          "UF/cargo/candidato ou use LIMIT menor")
    return _resposta(saida)


# --------------------------------------------------------------------------- #
# recursos
# --------------------------------------------------------------------------- #

@mcp.resource("radar://esquema", name="Esquema dos dados", mime_type="text/markdown")
def recurso_esquema() -> str:
    """Tabelas, colunas, atalhos e regras de consulta — o mesmo texto do site."""
    return esquema.instrucoes()


@mcp.resource("radar://resumo", name="Resumo do dia", mime_type="application/json")
def recurso_resumo() -> str:
    """O resumo.json publicado junto dos Parquet (totais, mudanças, série)."""
    banco = executor().banco
    return json.dumps({k: v for k, v in banco.resumo.items() if k != "arquivos"},
                      ensure_ascii=False)


# --------------------------------------------------------------------------- #
# app HTTP: /mcp (protocolo), /saude e /
# --------------------------------------------------------------------------- #

async def saude(_: Request) -> JSONResponse:
    if _executor is None or _servico is None or _servico.banco is None:
        return JSONResponse({"ok": False, "motivo": "carregando"}, status_code=503)
    b = _servico.banco
    return JSONResponse({"ok": True, "versao_dado": b.versao_dado, "publicado_em": b.publicado_em,
                         "versao_codigo": versao_codigo(), "tabelas": len(b.tabelas)})


async def raiz(_: Request) -> JSONResponse:
    return JSONResponse({
        "nome": "Radar dos Gastos — servidor MCP",
        "mcp": "/mcp (Streamable HTTP)",
        "api": "/api/v1/consulta?sql=...&v=<publicado_em> (GET; o SQL das páginas do site)",
        "site": SITE,
        "dados": "https://github.com/machadouglas/analise-gastos-campanha/releases/tag/dados",
    })


def criar_app(servico: dados.Servico | None = None):
    """App ASGI com o boot do banco no ciclo do Starlette. Stateless: qualquer
    processo responde qualquer requisição; resposta JSON (sem SSE) — mais
    simples de atravessar proxies e túneis."""
    # cada app ganha o próprio gerenciador de sessão (só pode iniciar uma vez)
    if hasattr(mcp, "_session_manager"):
        mcp._session_manager = None
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # servidor público atrás de proxy: a proteção contra DNS rebinding é para
        # servidores locais e recusaria o Host do domínio público
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    ciclo_mcp = app.router.lifespan_context

    @asynccontextmanager
    async def ciclo(app_):
        global _servico, _executor
        iniciado_aqui = None
        if _executor is None:
            _servico = servico or dados.Servico(DIR_CACHE, intervalo=INTERVALO)
            await asyncio.to_thread(_servico.iniciar)
            _executor = dados.Executor(_servico, timeout=TIMEOUT, max_simultaneas=MAX_SIMULTANEAS,
                                       max_simultaneas_sql=MAX_SIMULTANEAS_SQL,
                                       max_simultaneas_site=MAX_SIMULTANEAS_SITE,
                                       timeout_site=TIMEOUT_SITE, max_linhas=MAX_LINHAS)
            iniciado_aqui = _servico
        async with ciclo_mcp(app_):
            yield
        # só para o que este ciclo iniciou: um banco injetado (usar_banco) segue vivo
        if iniciado_aqui is not None:
            iniciado_aqui.parar()

    app.router.lifespan_context = ciclo
    app.router.routes.append(Route("/saude", saude, methods=["GET"]))
    app.router.routes.append(Route("/", raiz, methods=["GET"]))
    # a rota do site compartilha banco e executor (fila própria "site")
    app.router.routes.extend(api.criar_rotas(executor, versao_codigo))
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # access_log=False: o log de acesso do uvicorn (ligado por padrão) grava o IP
    # e a URL de cada requisição — e a URL de GET /api/v1/consulta É a consulta
    # (`q`/`sql`). A aplicação não registra quem perguntou o quê
    # (docs/arquitetura-mcp.md §8); o acesso fica só no log da borda.
    uvicorn.run(criar_app(), host=HOST, port=PORTA, log_level="info", proxy_headers=True,
                access_log=False)


if __name__ == "__main__":
    main()
