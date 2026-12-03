import ast
import asyncio
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import cliente_mcp as cliente
from cliente_mcp import ErroProtocolo, ErroTool, FalhaDeRede, Pausa, Recusa, Reserva

PASTA = Path(__file__).resolve().parent
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACE = cliente.abrir_trace(f"00-{TRACE_ID}-00f067aa0ba902b7-01")


def h(hora):
    return f"2026-11-03T{hora}:00-03:00"


def pedido(sala="sala-garagem", inicio="14:00", fim="15:00", responsavel="Marty"):
    return {"sala": sala, "inicio": h(inicio), "fim": h(fim), "responsavel": responsavel}


def pedir(trace=TRACE, **kw):
    return asyncio.run(cliente.pedir_reserva(pedido(**kw), trace))


def responder(pausa, escolha, trace=TRACE):
    return asyncio.run(cliente.responder_pausa(pausa, escolha, trace))


class ServidorFalso:
    """HTTP minimo que anota os corpos e responde o que o teste mandar."""

    def __init__(self, status=500, resposta=b"quebrou", espera=0):
        self.pedidos = pedidos = []

        class Tratador(BaseHTTPRequestHandler):
            def do_POST(self):
                corpo = self.rfile.read(int(self.headers["Content-Length"]))
                pedidos.append((dict(self.headers), json.loads(corpo)))
                time.sleep(espera)
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resposta)))
                    self.end_headers()
                    self.wfile.write(resposta)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Tratador)

    def __enter__(self):
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/mcp"
        return self

    def __exit__(self, *args):
        self.http.shutdown()
        self.http.server_close()


class ComServidor(unittest.TestCase):
    def setUp(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.porta = s.getsockname()[1]
        self.segredo = secrets.token_hex(32)
        self.log = tempfile.TemporaryFile()
        self.addCleanup(self.log.close)
        ambiente = mock.patch.dict(os.environ, MCP_URL=f"http://127.0.0.1:{self.porta}/mcp")
        ambiente.start()
        self.addCleanup(ambiente.stop)
        self.subir()
        self.addCleanup(self.parar)

    def subir(self, opcoes=()):
        self.processo = subprocess.Popen(
            [sys.executable, *opcoes, str(PASTA.parent / "servidor-mcp/servidor.py")],
            env={**os.environ, "MCP_PORT": str(self.porta), "REQUEST_STATE_SECRET": self.segredo},
            stdout=subprocess.DEVNULL, stderr=self.log)
        for _ in range(100):
            if self.processo.poll() is not None:
                raise RuntimeError("o servidor encerrou ao subir")
            try:
                socket.create_connection(("127.0.0.1", self.porta), 0.1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("o servidor nao subiu")

    def parar(self):
        self.processo.terminate()
        self.processo.wait()

    def ler_log(self):
        texto = os.pread(self.log.fileno(), 1_000_000, 0).decode()
        return re.findall(r'^metodo="(.*?)" id="(.*?)" traceparent="(.*?)"$', texto, re.M)


class ClienteTest(ComServidor):
    def test_reserva_livre(self):
        r = pedir(sala="sala-porao", inicio="09:00", fim="10:00")
        self.assertIsInstance(r, Reserva)
        self.assertEqual(r.dados["reserva"], "res-0003")
        self.assertEqual(r.dados["politica"], "2026-11-01")

    def test_politica_vem_do_resource(self):
        resultado = cliente.CallToolResult(
            content=[], structured_content={"reservado": True, "politica": "da tool"})
        r = cliente.interpretar(resultado, {}, "do resource")
        self.assertEqual(r.dados["politica"], "do resource")

    def test_pausa_e_escolha(self):
        pausa = pedir()
        self.assertIsInstance(pausa, Pausa)
        self.assertEqual(pausa.alternativas, ["sala-fusca", "sala-mirante"])
        self.assertNotIn(pausa.request_state, repr(pausa))
        r = responder(pausa, "sala-mirante")
        self.assertEqual((r.dados["sala"], r.dados["responsavel"]), ("sala-mirante", "Marty"))
        self.assertEqual(r.dados["politica"], "2026-11-01")

    def test_segunda_pausa(self):
        primeira = pedir()
        self.assertIsInstance(pedir(sala="sala-fusca"), Reserva)
        segunda = responder(primeira, "sala-fusca")
        self.assertEqual(segunda.alternativas, ["sala-mirante"])
        self.assertEqual(responder(segunda, "sala-mirante").dados["sala"], "sala-mirante")

    def test_recusa(self):
        self.assertEqual(responder(pedir(), None), Recusa("recusado"))

    def test_erro_da_tool(self):
        r = pedir(sala="sala-delorean")
        self.assertIsInstance(r, ErroTool)
        self.assertIn("Sala inexistente: sala-delorean", r.mensagem)

    def test_erro_de_protocolo(self):
        pausa = pedir()
        ruim = replace(pausa, request_state=pausa.request_state[:-6] + "AAAAAA")
        r = responder(ruim, "sala-fusca")
        self.assertIsInstance(r, ErroProtocolo)
        self.assertEqual(r.codigo, -32602)
        self.assertEqual(responder(pausa, "sala-porao").codigo, -32602)

    def test_servidor_desligado(self):
        pausa = pedir()
        self.parar()
        self.assertIsInstance(pedir(), FalhaDeRede)
        self.assertIsInstance(responder(pausa, "sala-fusca"), FalhaDeRede)

    def test_reinicio_na_pausa(self):
        pausa = pedir()
        self.parar()
        self.subir()
        self.assertEqual(responder(pausa, "sala-fusca").dados["sala"], "sala-fusca")

    def test_log_da_task(self):
        pausa = pedir()
        responder(pausa, "sala-fusca")
        log = self.ler_log()
        metodos = [m for m, _, _ in log]
        self.assertEqual(metodos, [
            "server/discover", "tools/list", "resources/read", "tools/call",
            "server/discover", "tools/list", "tools/call",
        ])
        self.assertEqual(len({i for _, i, _ in log}), len(log), "ids repetidos")
        self.assertEqual({t.split("-")[1] for _, _, t in log}, {TRACE_ID})
        self.assertEqual(len({t.split("-")[2] for _, _, t in log}), len(log), "spans repetidos")

    def test_tasks_simultaneas(self):
        async def duas():
            a, b = cliente.abrir_trace(None), cliente.abrir_trace(None)
            return await asyncio.gather(
                cliente.pedir_reserva(pedido(sala="sala-porao", inicio="09:00", fim="10:00"), a),
                cliente.pedir_reserva(pedido(sala="sala-aquario", inicio="09:00", fim="10:00"), b),
            ), {a.id, b.id}

        resultados, traces = asyncio.run(duas())
        self.assertEqual([r.dados["sala"] for r in resultados], ["sala-porao", "sala-aquario"])
        self.assertEqual({t.split("-")[1] for _, _, t in self.ler_log()}, traces)

    def test_trace(self):
        self.assertEqual(TRACE, cliente.Trace(TRACE_ID, "01"))
        self.assertEqual(cliente.abrir_trace(f"00-{TRACE_ID}-00f067aa0ba902b7-00").flags, "00")
        for ruim in (None, "", "lixo", f"00-{'0' * 32}-00f067aa0ba902b7-01",
                     f"00-{TRACE_ID}-{'0' * 16}-01", f"00-{TRACE_ID}-00f067aa0ba902b7-01\n"):
            novo = cliente.abrir_trace(ruim)
            self.assertRegex(novo.id, "^[0-9a-f]{32}$")
            self.assertNotEqual(novo.id, TRACE_ID)

    def test_request_na_rede(self):
        with ServidorFalso() as falso, mock.patch.dict(os.environ, MCP_URL=falso.url):
            r = pedir()
        self.assertIsInstance(r, ErroProtocolo)
        self.assertEqual(len(falso.pedidos), 1, "nao repete sozinho")
        headers, corpo = falso.pedidos[0]
        meta = corpo["params"]["_meta"]
        self.assertEqual(
            meta["io.modelcontextprotocol/clientCapabilities"], {"elicitation": {"form": {}}})
        self.assertEqual(meta["io.modelcontextprotocol/protocolVersion"], "2026-07-28")
        headers = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(headers["mcp-protocol-version"], "2026-07-28")
        self.assertEqual(headers["mcp-method"], corpo["method"])
        self.assertNotIn("mcp-session-id", headers)

    def test_servidor_mudo(self):
        with (ServidorFalso(espera=1.5) as falso, mock.patch.dict(os.environ, MCP_URL=falso.url),
              mock.patch.object(cliente, "TEMPO_LIMITE", 0.3)):
            self.assertIsInstance(pedir(), FalhaDeRede)
        self.assertEqual(len(falso.pedidos), 1, "nao repete sozinho")

    def test_agente_sem_regra_de_sala(self):
        arvore = ast.parse((PASTA / "cliente_mcp.py").read_text())
        textos = {n.value for n in ast.walk(arvore)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for proibido in ("capacidade", "08:00", "20:00", "salas.json", "reservas.json", "sala-fusca"):
            self.assertFalse([t for t in textos if proibido in t], proibido)


if __name__ == "__main__":
    unittest.main()
