import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import BaseModel

DADOS = Path(__file__).resolve().parent.parent / "dados"
SALAS = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
RESERVAS = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
VERSAO_POLITICA = POLITICA.splitlines()[0].removeprefix("versao:").strip()

FUSO = timezone(timedelta(hours=-3))
ABERTURA, FECHAMENTO = time(8), time(20)
DURACAO_MAXIMA = timedelta(hours=2)


class Sala(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[Sala]


class Conflito(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[Conflito]


class Reserva(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


SEGREDO = os.environ.get("REQUEST_STATE_SECRET", "")
if len(SEGREDO.encode()) < 32:
    sys.exit("Defina REQUEST_STATE_SECRET com 32 bytes ou mais.")

PERGUNTA = "escolha_de_sala"

mcp = MCPServer(
    "central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[SEGREDO], ttl=600),
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=SALAS)


def ler_data(campo: str, valor: str) -> datetime:
    try:
        data = datetime.fromisoformat(valor)
        if data.tzinfo is not None:
            return data.astimezone(FUSO)
    except (ValueError, OverflowError):
        pass
    raise ToolError(f"Data invalida: {campo} deve estar em ISO 8601 com fuso horario")


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    if all(s["id"] != sala for s in SALAS):
        raise ToolError(f"Sala inexistente: {sala}")
    de, ate = ler_data("inicio", inicio), ler_data("fim", fim)
    if ate <= de:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio")
    if not all(ABERTURA <= d.time() <= FECHAMENTO for d in (de, ate)):
        raise ToolError("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
    if ate - de > DURACAO_MAXIMA:
        raise ToolError("Duracao acima do limite: a politica permite no maximo 2 horas")
    return de, ate


def buscar_conflitos(sala: str, de: datetime, ate: datetime) -> list[dict]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala
        and datetime.fromisoformat(r["inicio"]) < ate
        and de < datetime.fromisoformat(r["fim"])
    ]


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    de, ate = validar(sala, inicio, fim)
    conflitos = buscar_conflitos(sala, de, ate)
    return Disponibilidade(sala=sala, livre=not conflitos, conflitos=conflitos)


def buscar_alternativas(sala: str, de: datetime, ate: datetime) -> list[str]:
    minimo = next(s["capacidade"] for s in SALAS if s["id"] == sala)
    livres = [
        s for s in SALAS if s["capacidade"] >= minimo and not buscar_conflitos(s["id"], de, ate)
    ]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:3]]


def exigir_formulario(ctx: Context) -> None:
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities else None
    # Como no SDK: elicitation vazio equivale a form; so url nao serve.
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="O cliente nao declarou elicitation em form mode",
            data={"requiredCapabilities": {"elicitation": {"form": {}}}},
        )


def perguntar_sala(pedido: dict, alternativas: list[str]) -> InputRequiredResult:
    escolha = {
        "type": "string",
        "title": "Sala",
        "description": "Sala alternativa escolhida",
        "enum": alternativas,
    }
    pergunta = ElicitRequestFormParams(
        mode="form",
        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        requested_schema={"type": "object", "properties": {"sala": escolha}, "required": ["sala"]},
    )
    # O SDK cifra o request_state na saida e o confere na volta.
    return InputRequiredResult(
        input_requests={PERGUNTA: ElicitRequest(params=pergunta)},
        request_state=json.dumps({"pedido": pedido, "alternativas": alternativas}),
    )


def ler_retomada(ctx: Context) -> tuple[dict, str | None]:
    """Devolve o pedido lacrado e a sala escolhida, ou None se a pessoa recusou."""
    resposta = (ctx.input_responses or {}).get(PERGUNTA)
    # Estado e resposta so valem juntos. O SDK ja conferiu o lacre, a validade e os argumentos.
    if ctx.request_state is None or not isinstance(resposta, ElicitResult):
        raise MCPError(code=INVALID_PARAMS, message="Retomada sem estado ou sem resposta valida")
    estado = json.loads(ctx.request_state)
    if resposta.action != "accept":
        return estado["pedido"], None
    escolhida = (resposta.content or {}).get("sala")
    if escolhida not in estado["alternativas"]:
        raise MCPError(code=INVALID_PARAMS, message="Escolha fora das alternativas oferecidas")
    return estado["pedido"], escolhida


# async e sem await: o SDK roda funcoes comuns em threads, e a reserva poderia ser duplicada.
@mcp.tool(
    description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."
)
async def reservar_sala(
    sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
) -> Reserva | InputRequiredResult:
    pedido = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    escolhida = sala
    if ctx.request_state is not None or ctx.input_responses is not None:
        pedido, escolhida = ler_retomada(ctx)
        if escolhida is None:
            return Reserva(reservado=False, motivo="recusado")
    de, ate = validar(escolhida, pedido["inicio"], pedido["fim"])
    if buscar_conflitos(escolhida, de, ate):
        alternativas = buscar_alternativas(pedido["sala"], de, ate)
        if not alternativas:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        exigir_formulario(ctx)
        return perguntar_sala(pedido, alternativas)
    dados = {**pedido, "sala": escolhida}
    id_reserva = f"res-{len(RESERVAS) + 1:04d}"
    RESERVAS.append({"id": id_reserva, **dados})
    return Reserva(reserva=id_reserva, politica=VERSAO_POLITICA, **dados)


@mcp.resource("politica://uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    return POLITICA


def registrar(corpo: bytes) -> None:
    try:
        pedido = json.loads(corpo)
    except (ValueError, RecursionError):
        pedido = None
    pedido = pedido if isinstance(pedido, dict) else {}
    params = pedido.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    campos = {"metodo": pedido.get("method"), "id": pedido.get("id")}
    if isinstance(meta, dict) and "traceparent" in meta:
        campos["traceparent"] = meta["traceparent"]
    # json.dumps escapa quebras de linha: o cliente nao consegue forjar linhas de log.
    print(" ".join(f"{k}={json.dumps(v)}" for k, v in campos.items()), file=sys.stderr, flush=True)


def sem_sessao(app):
    """Registra todo request e fecha o modo com sessao das revisoes antigas."""

    async def entrada(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)

        # Sem header de versao, ou com versao antiga, o SDK abriria uma sessao.
        # O valor vazio leva o request ao validador atual, que o recusa.
        nome = b"mcp-protocol-version"
        versoes = [v.decode("latin-1") for k, v in scope["headers"] if k == nome]
        if not versoes or any(v in HANDSHAKE_PROTOCOL_VERSIONS for v in versoes):
            outros = [(k, v) for k, v in scope["headers"] if k != nome]
            scope = {**scope, "headers": [*outros, (nome, b"")]}

        corpo = bytearray()
        registrado = False

        async def receber():
            nonlocal registrado
            mensagem = await receive()
            if mensagem["type"] == "http.request" and not registrado:
                corpo.extend(mensagem.get("body", b""))
                if not mensagem.get("more_body", False):
                    registrado = True
                    registrar(bytes(corpo))
            return mensagem

        try:
            await app(scope, receber, send)
        finally:
            if not registrado:
                registrar(bytes(corpo))

    return entrada


# Sem host, o SDK assume 127.0.0.1 e liga a protecao contra DNS rebinding.
app = sem_sessao(mcp.streamable_http_app(json_response=True))

if __name__ == "__main__":
    porta = int(os.environ.get("MCP_PORT", "7301"))
    uvicorn.run(app, host="127.0.0.1", port=porta, access_log=False)
