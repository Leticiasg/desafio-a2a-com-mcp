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


def h(hora):
    return f"2026-11-03T{hora}{':00' if len(hora) == 5 else ''}-03:00"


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
        if nome := params.get("name") or params.get("uri"):
            cabecalhos["Mcp-Name"] = nome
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

        consulta = {
            "name": "consultar_disponibilidade",
            "arguments": {"sala": "sala-aquario", "inicio": h("09:00"), "fim": h("10:00")},
        }
        for metodo, params, nome in (
            ("tools/call", consulta, "listar_salas"),
            ("tools/call", consulta, None),
            ("resources/read", {"uri": "politica://uso"}, "politica://outra"),
            ("resources/read", {"uri": "politica://uso"}, None),
        ):
            with self.subTest(metodo=metodo, nome=nome):
                self.recusado(self.chamar(metodo, params, Mcp_Name=nome), -32020)

    def test_politica(self):
        _, r, _ = self.chamar("resources/list")
        self.assertEqual(
            [(x["uri"], x["mimeType"]) for x in r["result"]["resources"]],
            [("politica://uso", "text/markdown")],
        )
        _, r, _ = self.chamar("resources/read", {"uri": "politica://uso"})
        texto = (PASTA.parent / "dados/politica-de-uso.md").read_text(encoding="utf-8")
        esperado = {"uri": "politica://uso", "mimeType": "text/markdown", "text": texto}
        self.assertEqual(r["result"]["contents"], [esperado])
        _, r, _ = self.chamar("resources/read", {"uri": "politica://inexistente"})
        self.assertEqual(r["error"]["code"], -32602)

    def consultar(self, sala, inicio, fim):
        args = {"sala": sala, "inicio": inicio, "fim": fim}
        params = {"name": "consultar_disponibilidade", "arguments": args}
        status, r, _ = self.chamar("tools/call", params)
        self.assertEqual((status, r["result"]["resultType"]), (200, "complete"))
        return r["result"]

    def test_consulta_livre(self):
        casos = {
            "abertura": (h("08:00"), h("10:00")),
            "fechamento e 2 horas": (h("18:00"), h("20:00")),
            "encosta antes": (h("13:00"), h("14:00")),
            "encosta depois": (h("15:00"), h("16:00")),
            "abertura em UTC": ("2026-11-03T11:00:00Z", "2026-11-03T13:00:00Z"),
            "fechamento em UTC": ("2026-11-03T21:00:00Z", "2026-11-03T23:00:00Z"),
            "vira o dia so no fuso pedido": (
                "2026-11-03T23:00:00+09:00", "2026-11-04T00:30:00+09:00"),
            "encosta em outro fuso": ("2026-11-03T18:00:00Z", "2026-11-03T19:00:00Z"),
        }
        for nome, (inicio, fim) in casos.items():
            with self.subTest(nome):
                r = self.consultar("sala-garagem", inicio, fim)
                esperado = {"sala": "sala-garagem", "livre": True, "conflitos": []}
                self.assertEqual(r.get("structuredContent"), esperado, r)
                self.assertEqual(json.loads(r["content"][0]["text"]), esperado)

    def test_consulta_em_conflito(self):
        reserva = {
            "id": "res-0001", "inicio": h("14:00"), "fim": h("15:00"), "responsavel": "Marty",
        }
        for inicio, fim in (
            (h("14:00"), h("15:00")),
            (h("13:30"), h("14:01")),
            (h("14:59"), h("16:00")),
            (h("14:15"), h("14:45")),
            (h("13:30"), h("15:30")),
            ("2026-11-03T17:30:00Z", "2026-11-03T18:30:00Z"),
        ):
            with self.subTest(inicio=inicio):
                r = self.consultar("sala-garagem", inicio, fim)
                esperado = {"sala": "sala-garagem", "livre": False, "conflitos": [reserva]}
                self.assertEqual(r.get("structuredContent"), esperado, r)
        r = self.consultar("sala-mirante", h("14:00"), h("15:00"))
        self.assertTrue(r["structuredContent"]["livre"], "reserva de outra sala")

    def test_consulta_recusada(self):
        sala = "Sala inexistente: sala-delorean"
        invertido = "Intervalo invalido: fim deve ser posterior a inicio"
        janela = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
        duracao = "Duracao acima do limite: a politica permite no maximo 2 horas"
        data = "Data invalida: {} deve estar em ISO 8601 com fuso horario"
        casos = [
            (h("07:59"), h("09:00"), janela),
            (h("19:00"), h("20:00:01"), janela),
            (h("08:00"), h("10:00:01"), duracao),
            (h("10:00"), h("10:00"), invertido),
            # mesma hora de relogio, mas 06:00 e 21:00 em -03:00
            ("2026-11-03T09:00:00Z", "2026-11-03T10:00:00Z", janela),
            ("2026-11-04T00:00:00Z", "2026-11-04T01:00:00Z", janela),
            # em -03:00, o fim cai antes do inicio
            (h("10:00"), "2026-11-03T12:30:00Z", invertido),
            # virada de dia
            (h("23:00"), "2026-11-04T01:00:00-03:00", janela),
            (h("19:00"), "2026-11-04T00:00:00-03:00", janela),
            (h("19:00"), "2026-11-04T09:00:00-03:00", duracao),
            # ordem: invertido antes da janela, janela antes da duracao
            (h("07:00"), h("06:00"), invertido),
            (h("07:00"), h("12:00"), janela),
            ("amanha", h("10:00"), data.format("inicio")),
            (h("09:00"), "2026-11-03T10:00:00", data.format("fim")),
            ("2026-11-03", h("10:00"), data.format("inicio")),
            ("2026-02-30T09:00:00-03:00", h("10:00"), data.format("inicio")),
            ("0001-01-01T00:00:00+14:00", h("10:00"), data.format("inicio")),
        ]
        casos = [("sala-aquario", *c) for c in casos]
        casos += [("sala-delorean", h("07:00"), h("06:00"), sala),
                  ("sala-delorean", "amanha", "amanha", sala)]
        for id_sala, inicio, fim, mensagem in casos:
            with self.subTest(inicio=inicio, fim=fim):
                r = self.consultar(id_sala, inicio, fim)
                self.assertIs(r["isError"], True)
                prefixo = "Error executing tool consultar_disponibilidade: "
                self.assertEqual(r["content"][0]["text"], prefixo + mensagem)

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
