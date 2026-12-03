import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PASTA = Path(__file__).resolve().parent
VERSAO = "2026-07-28"
K_VERSAO = "io.modelcontextprotocol/protocolVersion"
K_CAPS = "io.modelcontextprotocol/clientCapabilities"
META = {K_VERSAO: VERSAO, K_CAPS: {"elicitation": {"form": {}}}}
TRACE = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


class ServidorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            porta = s.getsockname()[1]
        cls.url = f"http://127.0.0.1:{porta}/mcp"
        cls.log = tempfile.TemporaryFile()
        cls.processo = subprocess.Popen(
            [sys.executable, str(PASTA / "servidor.py")],
            env={**os.environ, "MCP_PORT": str(porta)},
            stdout=subprocess.DEVNULL,
            stderr=cls.log,
        )
        cls.addClassCleanup(cls.log.close)
        cls.addClassCleanup(cls.processo.wait)
        cls.addClassCleanup(cls.processo.terminate)
        for _ in range(100):
            if cls.processo.poll() is not None:
                raise RuntimeError("o servidor encerrou ao subir")
            try:
                socket.create_connection(("127.0.0.1", porta), 0.1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("o servidor nao subiu")

    def chamar(self, metodo, params=None, meta=META, id="t", verbo="POST", **headers):
        params = {**(params or {}), **({} if meta is None else {"_meta": meta})}
        corpo = {"jsonrpc": "2.0", "id": id, "method": metodo, "params": params}
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": VERSAO,
            "Mcp-Method": metodo,
        }
        if "name" in params:
            cabecalhos["Mcp-Name"] = params["name"]
        cabecalhos.update({k.replace("_", "-"): v for k, v in headers.items()})
        cabecalhos = {k: v for k, v in cabecalhos.items() if v is not None}
        dados = json.dumps(corpo).encode() if verbo == "POST" else None
        req = urllib.request.Request(self.url, dados, cabecalhos, method=verbo)
        try:
            resposta = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as e:
            resposta = e
        with resposta:
            texto = resposta.read().decode()
            return resposta.status, json.loads(texto) if texto else {}, resposta.headers

    def recusado(self, resposta, codigo):
        self.assertEqual((resposta[0], resposta[1]["error"]["code"]), (400, codigo))

    def ler_log(self):
        return os.pread(self.log.fileno(), 1_000_000, 0).decode()

    def test_listar_salas(self):
        _, r, _ = self.chamar("tools/list")
        tool = {t["name"]: t for t in r["result"]["tools"]}["listar_salas"]
        self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertEqual(tool["outputSchema"]["required"], ["salas"])

        _, r, _ = self.chamar("tools/call", {"name": "listar_salas", "arguments": {}})
        salas = json.loads((PASTA.parent / "dados/salas.json").read_text())
        self.assertEqual(r["result"]["resultType"], "complete")
        self.assertEqual(r["result"]["structuredContent"], {"salas": salas})
        self.assertEqual(json.loads(r["result"]["content"][0]["text"]), {"salas": salas})

    def test_meta_obrigatorio(self):
        for meta in (None, {K_VERSAO: VERSAO}, {K_CAPS: {}}):
            for versao in (VERSAO, None, "2025-11-25"):
                with self.subTest(meta=meta, versao=versao):
                    r = self.chamar("tools/list", meta=meta, MCP_Protocol_Version=versao)
                    self.recusado(r, -32602)

    def test_nao_abre_sessao(self):
        for versao in (None, "2025-11-25"):
            r = self.chamar("initialize", meta=None, MCP_Protocol_Version=versao)
            self.recusado(r, -32602)
            self.assertNotIn("mcp-session-id", r[2])
            r = self.chamar("", verbo="GET", MCP_Protocol_Version=versao)
            self.assertEqual(r[0], 405)

    def test_header_diferente_do_corpo(self):
        self.recusado(self.chamar("tools/list", Mcp_Method="tools/call"), -32020)
        self.recusado(self.chamar("tools/list", MCP_Protocol_Version=None), -32020)

    def test_log(self):
        self.chamar("tools/list", meta={**META, "traceparent": TRACE}, id="com-trace")
        self.chamar("tools/list", meta=None, id="recusado")
        self.chamar("tools/list\nmetodo=falso", id="linha", Mcp_Method="tools/list")
        log = self.ler_log()
        self.assertIn(f'metodo="tools/list" id="com-trace" traceparent="{TRACE}"\n', log)
        self.assertIn('metodo="tools/list" id="recusado"\n', log)
        self.assertNotIn("\nmetodo=falso", log)


if __name__ == "__main__":
    unittest.main()
