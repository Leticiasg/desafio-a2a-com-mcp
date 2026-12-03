import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import test_cliente_mcp as base

PASTA = Path(__file__).resolve().parent
h = base.h


def reservar(sala="sala-garagem", inicio="14:00", fim="15:00", responsavel="Marty"):
    return f"reservar sala={sala} inicio={h(inicio)} fim={h(fim)} responsavel={responsavel}"


class Espelho:
    """Repassa tudo ao servidor MCP e guarda os corpos que passaram."""

    def __init__(self, destino):
        self.trocas = trocas = []

        class Tratador(BaseHTTPRequestHandler):
            def do_POST(self):
                corpo = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "connection", "content-length")}
                try:
                    r = urllib.request.urlopen(urllib.request.Request(destino, corpo, headers))
                except urllib.error.HTTPError as e:
                    r = e
                with r:
                    saida = r.read()
                trocas.append((json.loads(corpo), json.loads(saida)))
                self.send_response(r.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(saida)))
                self.end_headers()
                self.wfile.write(saida)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Tratador)
        self.url = f"http://127.0.0.1:{self.http.server_port}/mcp"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def fechar(self):
        self.http.shutdown()
        self.http.server_close()


class AgenteTest(base.ComServidor):
    def setUp(self):
        super().setUp()
        self.subir_agente()

    def subir_agente(self, **ambiente):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            porta = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{porta}"
        self.log_agente = tempfile.TemporaryFile()
        self.addCleanup(self.log_agente.close)
        agente = subprocess.Popen(
            [sys.executable, str(PASTA / "agente.py")],
            env={**os.environ, "AGENTE_PORT": str(porta), **ambiente},
            stdout=subprocess.DEVNULL, stderr=self.log_agente)
        self.addCleanup(agente.wait)
        self.addCleanup(agente.terminate)
        for _ in range(100):
            if agente.poll() is not None:
                raise RuntimeError("o agente encerrou ao subir")
            try:
                socket.create_connection(("127.0.0.1", porta), 0.1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("o agente nao subiu")

    def http(self, corpo, **headers):
        dados = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        req = urllib.request.Request(
            f"{self.url}/a2a", dados, {"Content-Type": "application/json", **headers})
        with urllib.request.urlopen(req, timeout=20) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "application/json")
            texto = r.read().decode()
        self.assertNotIn("v1.", texto, "requestState vazou")
        self.assertNotIn("requestState", texto)
        return json.loads(texto)

    def rpc(self, metodo, params, **headers):
        r = self.http({"jsonrpc": "2.0", "id": 7, "method": metodo, "params": params}, **headers)
        self.assertEqual((r["jsonrpc"], r["id"]), ("2.0", 7))
        return r

    def enviar(self, texto, configuracao=None, mensagem=None, **headers):
        msg = {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"text": texto}],
               **(mensagem or {})}
        params = {"message": msg}
        if configuracao:
            params["configuration"] = configuracao
        return self.rpc("SendMessage", params, **headers)

    def task(self, texto, **kw):
        return self.enviar(texto, **kw)["result"]["task"]

    def ver(self, task_id):
        return self.rpc("GetTask", {"id": task_id})["result"]["task"]

    def escolher(self, task, texto, **kw):
        return self.enviar(texto, mensagem={"taskId": task["id"]}, **kw)

    def assertPausada(self, task, *salas):
        self.assertEqual(task["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        linha = {"text": "alternativas: " + ", ".join(salas)}
        self.assertEqual(task["status"]["message"]["parts"], [linha])
        self.assertEqual(task["artifacts"], [])

    def assertReservada(self, task, sala):
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED", task["status"])
        dados = json.loads(task["artifacts"][0]["parts"][0]["text"])
        self.assertEqual(dados["sala"], sala)
        return dados

    def metodos(self):
        return [m for m, _, _ in self.ler_log()]

    def ler_log_agente(self):
        return os.pread(self.log_agente.fileno(), 1_000_000, 0).decode()

    def assertFalhou(self, task, mensagem):
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn(mensagem, task["status"]["message"]["parts"][0]["text"])
        self.assertEqual(task["history"][-1], task["status"]["message"])
        self.assertEqual(task["artifacts"], [])

    def assertErro(self, resposta, codigo):
        self.assertEqual(resposta["error"]["code"], codigo, resposta)
        self.assertNotIn("result", resposta)

    def test_card(self):
        exemplo = json.loads((PASTA.parent / "exemplos/wire/07-a2a-agent-card.json").read_text())
        esperado = exemplo["response"]["body"]
        esperado["supportedInterfaces"][0]["url"] = self.url.replace("127.0.0.1", "localhost") + "/a2a"
        with urllib.request.urlopen(f"{self.url}/.well-known/agent-card.json") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(json.load(r), esperado)

    def test_reserva_livre(self):
        task = self.task(reservar("sala-porao", "09:00", "10:00", "Doc Brown"))
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        [artifact] = task["artifacts"]
        self.assertEqual(artifact["name"], "reserva")
        self.assertEqual(json.loads(artifact["parts"][0]["text"]), {
            "reserva": "res-0003", "sala": "sala-porao", "inicio": h("09:00"), "fim": h("10:00"),
            "responsavel": "Doc Brown", "politica": "2026-11-01",
        })
        self.assertEqual([m["role"] for m in task["history"]], ["ROLE_USER", "ROLE_AGENT"])
        self.assertEqual(self.ver(task["id"]), task)
        outra = self.task(reservar("sala-porao", "11:00", "12:00"))
        self.assertNotEqual(outra["id"], task["id"])
        self.assertNotEqual(outra["contextId"], task["contextId"])

    def test_pausa(self):
        task = self.task(reservar())
        self.assertEqual(task["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        self.assertEqual(
            task["status"]["message"]["parts"], [{"text": "alternativas: sala-fusca, sala-mirante"}])
        self.assertEqual(task["artifacts"], [])
        # mesma forma dos exemplos 08 e 09
        for exemplo in ("08-a2a-send-message", "09-a2a-get-task-input-required"):
            corpo = json.loads((PASTA.parent / f"exemplos/wire/{exemplo}.json").read_text())
            modelo = corpo["response"]["body"]["result"]["task"]
            self.assertEqual(task.keys(), modelo.keys())
            self.assertEqual(task["status"]["message"].keys(), modelo["status"]["message"].keys())
            self.assertEqual([m.keys() for m in task["history"]], [m.keys() for m in modelo["history"]])
        self.assertEqual(self.ver(task["id"]), task)

    def test_get_task_durante(self):
        falso = base.ServidorFalso(espera=1.5)
        with falso:
            self.subir_agente(MCP_URL=falso.url)
            task = self.task(reservar(), configuracao={"returnImmediately": True})
            self.assertEqual(task["status"]["state"], "TASK_STATE_SUBMITTED")
            time.sleep(0.5)
            self.assertEqual(self.ver(task["id"])["status"]["state"], "TASK_STATE_WORKING")
            # no meio do caminho, nao aceita outra mensagem
            self.assertErro(self.enviar("x", mensagem={"taskId": task["id"]}), -32004)
            for _ in range(40):
                final = self.ver(task["id"])
                if final["status"]["state"] != "TASK_STATE_WORKING":
                    break
                time.sleep(0.1)
            self.assertFalhou(final, "Server returned an error response")

    def test_cliente_desconecta(self):
        corpo = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
            "messageId": "m", "role": "ROLE_USER",
            "parts": [{"text": reservar("sala-porao", "09:00", "10:00")}]}}}
        dados = json.dumps(corpo).encode()
        porta = int(self.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", porta)) as s:
            s.sendall(b"POST /a2a HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                      b"Content-Length: %d\r\n\r\n" % len(dados) + dados)
        for _ in range(50):
            metodos = [m for m, _, _ in self.ler_log()]
            if "tools/call" in metodos:
                break
            time.sleep(0.1)
        time.sleep(0.3)
        task = self.task(reservar("sala-porao", "09:00", "10:00"))
        self.assertEqual(task["status"]["state"], "TASK_STATE_INPUT_REQUIRED", "a reserva foi feita")

    def test_falhas(self):
        self.assertFalhou(self.task(reservar("sala-inexistente")), "Sala inexistente: sala-inexistente")
        for texto in ("ola", "", "escolha=sala-fusca", "reservar sala=sala-porao",
                      reservar(responsavel="   "), reservar("sala porao"), reservar() + "\nlixo"):
            with self.subTest(texto=texto):
                self.assertFalhou(self.task(texto), "Pedido fora do formato")
        # um surrogate solto nao derruba o agente nem prende a Task
        task = self.task(reservar("sala-porao", "09:00", "10:00", "\ud800"))
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.parar()
        self.assertFalhou(self.task(reservar()), "Servidor MCP indisponivel")

    def test_request_invalido(self):
        for corpo in (b"{", b"", b"\xff", b'{"a": NaN}', b"[" * 100_000):
            self.assertErro(self.http(corpo), -32700)
        certo = {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "x"}}
        for corpo in ([], [certo], 1, None, {}, {**certo, "jsonrpc": "1.0"}, {**certo, "method": 1},
                      {**certo, "id": None}, {**certo, "id": 1.5}, {**certo, "id": True}):
            self.assertErro(self.http(corpo), -32600)
        self.assertErro(self.rpc("message/send", {}), -32601)
        msg = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": "ola"}]}
        for params in (
            [], None, {}, {"message": None}, {"message": {}},
            {"message": {**msg, "role": "ROLE_AGENT"}}, {"message": {**msg, "messageId": ""}},
            {"message": {**msg, "messageId": 1}}, {"message": {**msg, "parts": []}},
            {"message": {**msg, "parts": "ola"}}, {"message": {**msg, "parts": ["ola"]}},
            {"message": {**msg, "taskId": 1}}, {"message": {**msg, "taskId": ""}},
            {"message": {**msg, "taskId": None}}, {"message": {**msg, "contextId": {}}},
            {"message": msg, "configuration": "x"},
        ):
            with self.subTest(params=params):
                self.assertErro(self.rpc("SendMessage", params), -32602)
        for parte in ({"data": {}}, {"text": 1}, {}):
            self.assertErro(self.rpc("SendMessage", {"message": {**msg, "parts": [parte]}}), -32005)
        self.assertErro(self.rpc("GetTask", {}), -32602)
        self.assertErro(self.rpc("GetTask", {"id": 1}), -32602)

    def test_task_desconhecida(self):
        for r in (self.rpc("GetTask", {"id": "task-nada"}),
                  self.enviar("escolha=x", mensagem={"taskId": "task-nada"})):
            self.assertErro(r, -32001)
            [info] = r["error"]["data"]
            self.assertEqual(info["@type"], "type.googleapis.com/google.rpc.ErrorInfo")
            self.assertEqual(info["reason"], "TASK_NOT_FOUND")

    def test_task_terminada(self):
        feita = self.task(reservar("sala-porao", "09:00", "10:00"))
        falhou = self.task("ola")
        for task in (feita, falhou):
            r = self.enviar(reservar("sala-porao", "11:00", "12:00"), mensagem={"taskId": task["id"]})
            self.assertErro(r, -32004)
            self.assertEqual(self.ver(task["id"]), task)

    def test_contexto(self):
        task = self.task("ola", mensagem={"contextId": "ctx-meu"})
        self.assertEqual(task["contextId"], "ctx-meu")
        r = self.enviar("x", mensagem={"taskId": task["id"], "contextId": "ctx-outro"})
        self.assertErro(r, -32602)

    def test_versao(self):
        for versao in ("1.0", "1.0.0", ""):
            self.assertErro(self.rpc("GetTask", {"id": "x"}, A2A_Version=versao), -32001)
        for versao in ("0.3", "2.0", "1.1", "1.01"):
            self.assertErro(self.rpc("GetTask", {"id": "x"}, A2A_Version=versao), -32009)

    def test_traceparent(self):
        self.task(reservar(), traceparent=f"00-{base.TRACE_ID}-00f067aa0ba902b7-01")
        log = self.ler_log()
        self.assertEqual([m for m, _, _ in log][-1], "tools/call")
        self.assertEqual({t.split("-")[1] for _, _, t in log}, {base.TRACE_ID})

    def test_simultaneas(self):
        with ThreadPoolExecutor(5) as executor:
            tasks = list(executor.map(
                lambda i: self.task(reservar("sala-porao", f"{9 + i:02}:00", f"{10 + i:02}:00", f"P{i}")),
                range(5)))
        for i, task in enumerate(tasks):
            dados = json.loads(task["artifacts"][0]["parts"][0]["text"])
            self.assertEqual((dados["inicio"], dados["responsavel"]), (h(f"{9 + i:02}:00"), f"P{i}"))

    def test_continuacao_do_exemplo(self):
        # no exemplo, a Fusca ja estava ocupada e so sobrava a Mirante
        self.task(reservar("sala-fusca"))
        pausada = self.task(reservar())
        self.assertPausada(pausada, "sala-mirante")
        task = self.escolher(pausada, "escolha=sala-mirante")["result"]["task"]
        corpo = json.loads((PASTA.parent / "exemplos/wire/10-a2a-send-message-continuacao.json").read_text())
        modelo = corpo["response"]["body"]["result"]["task"]
        self.assertEqual(task.keys(), modelo.keys())
        self.assertEqual((task["id"], task["contextId"]), (pausada["id"], pausada["contextId"]))
        self.assertEqual(task["status"]["state"], modelo["status"]["state"])
        self.assertEqual([m["parts"] for m in task["history"]][:3],
                         [m["parts"] for m in modelo["history"]][:3])
        self.assertEqual([m.keys() for m in task["history"]], [m.keys() for m in modelo["history"]])
        dados = self.assertReservada(task, "sala-mirante")
        esperado = json.loads(modelo["artifacts"][0]["parts"][0]["text"])
        self.assertEqual({**dados, "reserva": None}, {**esperado, "reserva": None})
        self.assertEqual(list(dados), list(esperado))
        self.assertEqual(self.ver(task["id"]), task)
        # terminada: recusa mais mensagens e nao muda
        for texto in ("escolha=sala-fusca", "escolha=recusar", reservar("sala-porao")):
            self.assertErro(self.escolher(task, texto), -32004)
        self.assertEqual(self.ver(task["id"]), task)

    def test_recusa(self):
        pausada = self.task(reservar())
        task = self.escolher(pausada, "escolha=recusar")["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")
        self.assertEqual(task["artifacts"], [])
        self.assertErro(self.escolher(task, "escolha=sala-fusca"), -32004)
        self.assertPausada(self.task(reservar()), "sala-fusca", "sala-mirante")

    def test_escolha_errada_e_certa(self):
        pausada = self.task(reservar())
        antes = self.metodos()
        for texto in ("escolha=sala-aquario", "escolha=sala-garagem", "escolha=", "escolha=Recusar",
                      "escolha=sala-fusca, sala-mirante", "sala-fusca", "ola", "", reservar("sala-porao")):
            with self.subTest(texto=texto):
                task = self.escolher(pausada, texto)["result"]["task"]
                self.assertPausada(task, "sala-fusca", "sala-mirante")
        self.assertEqual(self.metodos(), antes, "escolha errada nao chega ao servidor MCP")
        self.assertReservada(self.escolher(pausada, "escolha=sala-fusca")["result"]["task"], "sala-fusca")

    def test_segunda_pausa(self):
        pausada = self.task(reservar())
        self.task(reservar("sala-fusca"))
        task = self.escolher(pausada, "escolha=sala-fusca")["result"]["task"]
        self.assertPausada(task, "sala-mirante")
        self.assertPausada(self.escolher(pausada, "escolha=sala-fusca")["result"]["task"], "sala-mirante")
        self.assertReservada(self.escolher(pausada, "escolha=sala-mirante")["result"]["task"], "sala-mirante")

    def test_sem_alternativa_na_volta(self):
        pausada = self.task(reservar())
        self.task(reservar("sala-fusca"))
        self.task(reservar("sala-mirante"))
        self.assertFalhou(self.escolher(pausada, "escolha=sala-fusca")["result"]["task"],
                          "Sem alternativas disponiveis no intervalo")

    def test_duas_pausadas_em_ordem_trocada(self):
        a = self.task(reservar("sala-fusca", "16:00", "17:00", "Lorraine"))
        b = self.task(reservar(responsavel="George"))
        rb = self.assertReservada(self.escolher(b, "escolha=sala-mirante")["result"]["task"], "sala-mirante")
        ra = self.assertReservada(self.escolher(a, "escolha=sala-mirante")["result"]["task"], "sala-mirante")
        self.assertEqual((ra["inicio"], ra["responsavel"]), (h("16:00"), "Lorraine"))
        self.assertEqual((rb["inicio"], rb["responsavel"]), (h("14:00"), "George"))
        self.assertNotEqual(ra["reserva"], rb["reserva"])

    def test_respostas_simultaneas(self):
        for rodada in range(3):
            pausada = self.task(reservar("sala-garagem", "14:00", "15:00"))
            salas = pausada["status"]["message"]["parts"][0]["text"].removeprefix("alternativas: ").split(", ")
            if pausada["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
                break
            with ThreadPoolExecutor(10) as executor:
                rs = list(executor.map(
                    lambda i: self.escolher(pausada, f"escolha={salas[i % len(salas)]}"), range(10)))
            feitas = [r for r in rs if "result" in r]
            self.assertEqual(len(feitas), 1, rs)
            for r in rs:
                if r not in feitas:
                    self.assertErro(r, -32004)
            self.assertEqual(len(self.ver(pausada["id"])["artifacts"]), 1)
        self.assertGreater(rodada, 0)

    def test_pausa_vencida(self):
        pausada = self.task(reservar())
        self.parar()
        # o mesmo servidor, com o relogio 601 segundos adiantado
        adiantar = ("import runpy, sys, time; agora = time.time; time.time = lambda: agora() + 601; "
                    "runpy.run_path(sys.argv[1], run_name='__main__')")
        self.subir(["-c", adiantar])
        task = self.escolher(pausada, "escolha=sala-fusca")["result"]["task"]
        self.assertFalhou(task, "A pausa expirou ou nao vale mais")
        self.assertIn("requestState rejected on tools/call: expired",
                      os.pread(self.log.fileno(), 1_000_000, 0).decode())

    def test_servidor_desligado_na_pausa(self):
        pausada = self.task(reservar())
        self.parar()
        self.assertFalhou(self.escolher(pausada, "escolha=sala-fusca")["result"]["task"],
                          "Servidor MCP indisponivel")

    def test_reinicio_na_pausa(self):
        pausada = self.task(reservar())
        self.parar()
        self.subir()
        self.assertReservada(self.escolher(pausada, "escolha=sala-fusca")["result"]["task"], "sala-fusca")

    def test_o_que_vai_para_o_servidor(self):
        espelho = Espelho(os.environ["MCP_URL"])
        self.addCleanup(espelho.fechar)
        self.subir_agente(MCP_URL=espelho.url)
        outro = "0af7651916cd43dd8448eb211c80319c"
        pausada = self.task(reservar(), traceparent=f"00-{base.TRACE_ID}-00f067aa0ba902b7-01")
        task = self.escolher(
            pausada, "escolha=sala-fusca", traceparent=f"00-{outro}-00f067aa0ba902b7-01")["result"]["task"]
        self.assertReservada(task, "sala-fusca")

        [(pedido, pergunta), (volta, _)] = [
            (e, s) for e, s in espelho.trocas if e["method"] == "tools/call"]
        self.assertNotEqual(pedido["id"], volta["id"])
        self.assertEqual(volta["params"]["arguments"], pedido["params"]["arguments"])
        estado = pergunta["result"]["requestState"]
        self.assertEqual(volta["params"]["requestState"], estado)
        [chave] = pergunta["result"]["inputRequests"]
        self.assertEqual(volta["params"]["inputResponses"],
                         {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}})
        traces = {e["params"]["_meta"]["traceparent"].split("-")[1] for e, _ in espelho.trocas}
        self.assertEqual(traces, {base.TRACE_ID}, "vale o primeiro trace-id da Task")
        self.assertNotIn(estado, self.ler_log_agente())
        self.assertNotIn(estado, json.dumps([pausada, task, self.ver(task["id"])]))

    def test_deterministico(self):
        a, b = self.task(reservar()), self.task(reservar())
        self.assertEqual(a["status"]["message"]["parts"], b["status"]["message"]["parts"])


if __name__ == "__main__":
    unittest.main()
