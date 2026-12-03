import json
import os
import sys
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import BaseModel

DADOS = Path(__file__).resolve().parent.parent / "dados"
SALAS = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))


class Sala(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[Sala]


mcp = MCPServer("central-de-salas", version="1.0.0")


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=SALAS)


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
