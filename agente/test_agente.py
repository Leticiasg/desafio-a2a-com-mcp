import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import test_cliente_mcp as base

PASTA = Path(__file__).resolve().parent
h = base.h


def reservar(sala="sala-garagem", inicio="14:00", fim="15:00", responsavel="Marty"):
    return f"reservar sala={sala} inicio={h(inicio)} fim={h(fim)} responsavel={responsavel}"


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
        # a continuacao ainda nao existe e nao muda a Task
        self.assertErro(self.enviar("escolha=sala-fusca", mensagem={"taskId": task["id"]}), -32004)
        self.assertEqual(self.ver(task["id"]), task)
        self.log_agente.seek(0)
        self.assertNotIn(b"v1.", self.log_agente.read())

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

    def test_deterministico(self):
        a, b = self.task(reservar()), self.task(reservar())
        self.assertEqual(a["status"]["message"]["parts"], b["status"]["message"]["parts"])


if __name__ == "__main__":
    unittest.main()
