import os
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CONNECTION_CLOSED,
    REQUEST_TIMEOUT,
    CallToolResult,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import ValidationError

TOOL = "reservar_sala"
POLITICA = "politica://uso"
TEMPO_LIMITE = 30.0
FORMULARIO = {"elicitation": {"form": {}}}


@dataclass(frozen=True)
class Reserva:
    dados: dict[str, Any]


@dataclass(frozen=True)
class Pausa:
    pedido: dict[str, str]
    alternativas: list[str]
    politica: str
    chave: str
    request_state: str = field(repr=False)


@dataclass(frozen=True)
class Recusa:
    motivo: str


@dataclass(frozen=True)
class ErroTool:
    mensagem: str


@dataclass(frozen=True)
class ErroProtocolo:
    codigo: int | None
    mensagem: str


@dataclass(frozen=True)
class FalhaDeRede:
    mensagem: str


Resultado = Reserva | Pausa | Recusa | ErroTool | ErroProtocolo | FalhaDeRede


@dataclass(frozen=True)
class Trace:
    id: str
    flags: str = "01"


def abrir_trace(traceparent: str | None) -> Trace:
    """Mantem o trace-id recebido; sem header valido, cria um."""
    achado = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})", traceparent or "")
    if achado and int(achado[1], 16) and int(achado[2], 16):
        return Trace(achado[1], achado[3])
    return Trace(secrets.token_hex(16))


class Despachante(JSONRPCDispatcher):
    """Carimba todo request: so form, trace-id da Task, id unico e tempo limite."""

    def __init__(self, leitura, escrita, trace: Trace) -> None:
        super().__init__(leitura, escrita)
        self.trace = trace

    async def send_raw_request(self, method, params, opts=None, **kw):
        # O ClientSession so sabe declarar form junto com url, que o agente nao atende.
        meta = {
            **((params or {}).get("_meta") or {}),
            CLIENT_CAPABILITIES_META_KEY: FORMULARIO,
            "traceparent": f"00-{self.trace.id}-{secrets.token_hex(8)}-{self.trace.flags}",
        }
        # O discover ignora o read_timeout_seconds da sessao, entao o limite entra aqui.
        opts = {
            **(opts or {}),
            "request_id": f"req-{secrets.token_hex(8)}",
            "timeout": TEMPO_LIMITE,
        }
        return await super().send_raw_request(method, {**(params or {}), "_meta": meta}, opts, **kw)


async def pedir_reserva(pedido: dict[str, str], trace: Trace) -> Resultado:
    async def acao(sessao: ClientSession) -> Resultado:
        conteudo = (await sessao.read_resource(POLITICA)).contents[0].text
        politica = conteudo.splitlines()[0].removeprefix("versao:").strip()
        resultado = await sessao.call_tool(TOOL, pedido, allow_input_required=True)
        return interpretar(resultado, pedido, politica)

    return await conversar(trace, acao)


async def responder_pausa(pausa: Pausa, escolha: str | None, trace: Trace) -> Resultado:
    """Repete o pedido com a resposta; escolha None e recusa."""
    if escolha is None:
        resposta = ElicitResult(action="decline")
    else:
        resposta = ElicitResult(action="accept", content={"sala": escolha})

    async def acao(sessao: ClientSession) -> Resultado:
        resultado = await sessao.call_tool(
            TOOL,
            pausa.pedido,
            input_responses={pausa.chave: resposta},
            request_state=pausa.request_state,
            allow_input_required=True,
        )
        return interpretar(resultado, pausa.pedido, pausa.politica)

    return await conversar(trace, acao)


def interpretar(
    resultado: CallToolResult | InputRequiredResult, pedido: dict[str, str], politica: str
) -> Resultado:
    if isinstance(resultado, InputRequiredResult):
        return ler_pergunta(resultado, pedido, politica)
    if resultado.is_error:
        return ErroTool(" ".join(c.text for c in resultado.content if c.type == "text"))
    dados = resultado.structured_content or {}
    if not dados.get("reservado"):
        return Recusa(dados.get("motivo") or "")
    return Reserva({**dados, "politica": politica})


def ler_pergunta(
    resultado: InputRequiredResult, pedido: dict[str, str], politica: str
) -> Pausa | ErroProtocolo:
    match list((resultado.input_requests or {}).items()):
        case [(chave, ElicitRequest(params=ElicitRequestFormParams() as pergunta))]:
            campo = pergunta.requested_schema.get("properties", {}).get("sala", {})
            # Com uma so opcao, alguns servidores mandam const no lugar de enum.
            opcoes = campo.get("enum") or ([campo["const"]] if "const" in campo else [])
            if opcoes and resultado.request_state is not None:
                return Pausa(pedido, opcoes, politica, chave, resultado.request_state)
    return ErroProtocolo(None, "O servidor fez uma pergunta em formato inesperado")


async def conversar(
    trace: Trace, acao: Callable[[ClientSession], Awaitable[Resultado]]
) -> Resultado:
    url = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
    try:
        async with streamable_http_client(url) as canais:
            despachante = Despachante(*canais, trace)
            async with ClientSession(dispatcher=despachante) as sessao:
                await sessao.discover()
                # Antes de toda chamada: sem a lista, o SDK a buscaria depois do tools/call.
                tools = (await sessao.list_tools()).tools
                if all(t.name != TOOL for t in tools):
                    return ErroProtocolo(None, f"O servidor nao oferece {TOOL}")
                return await acao(sessao)
    except Exception as erro:
        return classificar(erro)


def classificar(erro: Exception) -> ErroProtocolo | FalhaDeRede:
    causas = list(achatar(erro))
    for causa in causas:
        if isinstance(causa, httpx2.TransportError) or (
            isinstance(causa, MCPError) and causa.code in (CONNECTION_CLOSED, REQUEST_TIMEOUT)
        ):
            return FalhaDeRede("Servidor MCP indisponivel")
    for causa in causas:
        if isinstance(causa, MCPError):
            return ErroProtocolo(causa.code, causa.message)
    # RuntimeError e ValidationError: o SDK recusou o formato da resposta.
    if all(isinstance(c, RuntimeError | ValidationError) for c in causas):
        return ErroProtocolo(None, "Resposta inesperada do servidor MCP")
    raise erro


def achatar(erro: BaseException):
    if isinstance(erro, BaseExceptionGroup):
        for parte in erro.exceptions:
            yield from achatar(parte)
    else:
        yield erro
