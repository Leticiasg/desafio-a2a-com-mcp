import asyncio
import json
import logging
import os
import re
import secrets
from collections.abc import Awaitable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from cliente_mcp import (
    ErroProtocolo,
    ErroTool,
    FalhaDeRede,
    Pausa,
    Recusa,
    Reserva,
    Resultado,
    Trace,
    abrir_trace,
    pedir_reserva,
    responder_pausa,
)
from fastapi import FastAPI, Request, Response

PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
TERMINAIS = {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED"}
FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
CAMPOS_DO_ARTIFACT = ("reserva", "sala", "inicio", "fim", "responsavel", "politica")

CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [
        {
            "url": f"http://localhost:{PORTA}/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. "
            "Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


@dataclass
class Task:
    trace: Trace
    contexto: str
    id: str = field(default_factory=lambda: novo_id("task"))
    status: dict[str, Any] = field(default_factory=lambda: {"state": "TASK_STATE_SUBMITTED"})
    historico: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    # Fica so aqui: publicar() lista os campos que saem, e a pausa nao e um deles.
    pausa: Pausa | None = field(default=None, repr=False)

    def mudar(self, estado: str, texto: str) -> None:
        mensagem = {
            "messageId": novo_id("msg"),
            "role": "ROLE_AGENT",
            "parts": [{"text": texto}],
            "taskId": self.id,
            "contextId": self.contexto,
        }
        self.historico.append(mensagem)
        self.status = {"state": estado, "message": mensagem}

    def publicar(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "contextId": self.contexto,
            "status": self.status,
            "history": self.historico,
            "artifacts": self.artifacts,
        }


# shortcut: Tasks em memoria, sem limite; trocar por banco se precisar sobreviver a reinicio.
TASKS: dict[str, Task] = {}
EM_ANDAMENTO: set[asyncio.Task] = set()


class ErroA2A(Exception):
    def __init__(self, codigo: int, mensagem: str, motivo: str | None = None, **metadata: str):
        self.corpo: dict[str, Any] = {"code": codigo, "message": mensagem}
        if motivo:
            info = {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": motivo,
                "domain": "a2a-protocol.org",
            }
            self.corpo["data"] = [{**info, "metadata": metadata} if metadata else info]


def ler_pedido(texto: str) -> dict[str, str] | None:
    achado = re.fullmatch(
        r"reservar sala=(?P<sala>\S+) inicio=(?P<inicio>\S+) fim=(?P<fim>\S+)"
        r" responsavel=(?P<responsavel>\S.*)",
        texto.strip(),
    )
    return achado.groupdict() if achado else None


def perguntar(task: Task, pausa: Pausa) -> None:
    """O input_required do MCP vira INPUT_REQUIRED na Task, que guarda a propria pausa."""
    task.pausa = pausa
    task.mudar("TASK_STATE_INPUT_REQUIRED", f"alternativas: {', '.join(pausa.alternativas)}")


def aplicar(task: Task, resultado: Resultado) -> None:
    match resultado:
        case Reserva(dados):
            artifact = json.dumps({c: dados.get(c) for c in CAMPOS_DO_ARTIFACT})
            task.artifacts.append(
                {"artifactId": novo_id("art"), "name": "reserva", "parts": [{"text": artifact}]}
            )
            texto = f"Reserva {dados.get('reserva')} confirmada na {dados.get('sala')}."
            task.mudar("TASK_STATE_COMPLETED", texto)
        case Pausa():
            perguntar(task, resultado)
        case Recusa(motivo):
            task.mudar("TASK_STATE_CANCELED", motivo)
        case ErroTool(mensagem) | ErroProtocolo(mensagem=mensagem) | FalhaDeRede(mensagem):
            task.mudar("TASK_STATE_FAILED", mensagem)


async def concluir(task: Task, chamada: Awaitable[Resultado]) -> None:
    try:
        aplicar(task, await chamada)
    except Exception:
        # Sem isto, a Task ficaria em WORKING para sempre.
        logging.exception("erro inesperado na Task %s", task.id)
        task.mudar("TASK_STATE_FAILED", "Erro interno do agente")


async def executar(task: Task, texto: str) -> None:
    task.status = {"state": "TASK_STATE_WORKING"}
    pedido = ler_pedido(texto)
    if pedido is None:
        return task.mudar("TASK_STATE_FAILED", f"Pedido fora do formato. Use: {FORMATO}")
    await concluir(task, pedir_reserva(pedido, task.trace))


async def retomar(pausa: Pausa, escolha: str, trace: Trace) -> Resultado:
    resultado = await responder_pausa(pausa, None if escolha == "recusar" else escolha, trace)
    if isinstance(resultado, ErroProtocolo) and resultado.codigo == -32602:
        return ErroProtocolo(-32602, "A pausa expirou ou nao vale mais. Envie o pedido de novo.")
    return resultado


def continuar(task: Task, texto: str) -> Coroutine[Any, Any, None] | None:
    """Devolve a retomada a executar, ou None se a escolha nao serve."""
    pausa = task.pausa
    achado = re.fullmatch(r"escolha=(\S+)", texto.strip())
    if achado is None or achado[1] not in [*pausa.alternativas, "recusar"]:
        perguntar(task, pausa)
        return None
    # Sem await ate aqui: uma segunda resposta ja encontra a Task em WORKING.
    task.pausa = None
    task.status = {"state": "TASK_STATE_WORKING"}
    return concluir(task, retomar(pausa, achado[1], task.trace))


def ler_mensagem(params: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Devolve a mensagem so com os campos conhecidos, e o texto dela."""
    mensagem = params.get("message")
    if not isinstance(mensagem, dict) or mensagem.get("role") != "ROLE_USER":
        raise ErroA2A(-32602, "message invalida")
    partes = mensagem.get("parts")
    ids = {c: mensagem[c] for c in ("messageId", "taskId", "contextId") if c in mensagem}
    if (
        "messageId" not in ids
        or not all(isinstance(v, str) and v for v in ids.values())
        or not isinstance(partes, list)
        or not partes
        or not all(isinstance(p, dict) for p in partes)
    ):
        raise ErroA2A(-32602, "message invalida")
    if not all(isinstance(p.get("text"), str) for p in partes):
        raise ErroA2A(-32005, "So aceito partes de texto", "CONTENT_TYPE_NOT_SUPPORTED")
    textos = [p["text"] for p in partes]
    limpa = {**ids, "role": "ROLE_USER", "parts": [{"text": t} for t in textos]}
    return limpa, " ".join(textos)


def buscar_task(task_id: Any) -> Task:
    if not isinstance(task_id, str):
        raise ErroA2A(-32602, "id da Task invalido")
    if task_id not in TASKS:
        raise ErroA2A(-32001, "Task nao encontrada", "TASK_NOT_FOUND", taskId=task_id)
    return TASKS[task_id]


async def enviar_mensagem(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    mensagem, texto = ler_mensagem(params)
    configuracao = params.get("configuration") or {}
    if not isinstance(configuracao, dict):
        raise ErroA2A(-32602, "configuration invalida")
    if "taskId" in mensagem:
        task = buscar_task(mensagem["taskId"])
        if mensagem.get("contextId", task.contexto) != task.contexto:
            raise ErroA2A(-32602, "contextId nao pertence a Task")
        if task.status["state"] != "TASK_STATE_INPUT_REQUIRED":
            terminou = task.status["state"] in TERMINAIS
            motivo = "A Task ja terminou" if terminou else "A Task esta em andamento"
            raise ErroA2A(-32004, motivo, "UNSUPPORTED_OPERATION", taskId=task.id)
        task.historico.append(mensagem)
        acao = continuar(task, texto)
        if acao is None:
            return {"task": task.publicar()}
    else:
        task = Task(abrir_trace(traceparent), mensagem.get("contextId") or novo_id("ctx"))
        task.historico.append(mensagem)
        TASKS[task.id] = task
        acao = executar(task, texto)

    # Tarefa separada: se o cliente desconectar, o pedido ao MCP nao e cortado no meio.
    execucao = asyncio.create_task(acao)
    EM_ANDAMENTO.add(execucao)
    execucao.add_done_callback(EM_ANDAMENTO.discard)
    if configuracao.get("returnImmediately") is not True:
        await asyncio.wait([execucao])
    return {"task": task.publicar()}


async def consultar_task(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    return {"task": buscar_task(params.get("id")).publicar()}


METODOS = {"SendMessage": enviar_mensagem, "GetTask": consultar_task}


def recusar_constante(nome: str) -> None:
    raise ValueError(f"{nome} nao e JSON")


async def atender(request: Request) -> dict[str, Any]:
    id_pedido = None
    try:
        try:
            pedido = json.loads(await request.body(), parse_constant=recusar_constante)
        except (ValueError, RecursionError):
            raise ErroA2A(-32700, "JSON invalido") from None
        if not isinstance(pedido, dict):
            raise ErroA2A(-32600, "Request invalido")
        if isinstance(pedido.get("id"), str | int) and not isinstance(pedido["id"], bool):
            id_pedido = pedido["id"]
        metodo, params = pedido.get("method"), pedido.get("params", {})
        if id_pedido is None or pedido.get("jsonrpc") != "2.0" or not isinstance(metodo, str):
            raise ErroA2A(-32600, "Request invalido")
        # Sem header, a spec supoe 0.3; este agente supoe 1.0, que e a unica versao dele.
        versao = request.headers.get("a2a-version") or "1.0"
        if versao != "1.0" and not versao.startswith("1.0."):
            raise ErroA2A(-32009, "Versao nao suportada", "VERSION_NOT_SUPPORTED")
        if metodo not in METODOS:
            raise ErroA2A(-32601, "Metodo desconhecido")
        if not isinstance(params, dict):
            raise ErroA2A(-32602, "params invalido")
        resultado = await METODOS[metodo](params, request.headers.get("traceparent"))
        return {"jsonrpc": "2.0", "id": id_pedido, "result": resultado}
    except ErroA2A as erro:
        return {"jsonrpc": "2.0", "id": id_pedido, "error": erro.corpo}


app = FastAPI(openapi_url=None)


@app.get("/.well-known/agent-card.json")
def agent_card() -> dict[str, Any]:
    return CARD


@app.post("/a2a")
async def a2a(request: Request) -> Response:
    # json.dumps escapa tudo em ASCII: texto estranho do cliente nao derruba a resposta.
    return Response(json.dumps(await atender(request)), media_type="application/json")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORTA, access_log=False)
