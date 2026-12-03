import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mcp.server.request_state import AESGCMRequestStateCodec

PASTA = Path(__file__).resolve().parent
SEGREDO = secrets.token_hex(32)
VERSAO = "2026-07-28"
K_VERSAO = "io.modelcontextprotocol/protocolVersion"
K_CAPS = "io.modelcontextprotocol/clientCapabilities"
META = {K_VERSAO: VERSAO, K_CAPS: {"elicitation": {"form": {}}}}
TRACE = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def h(hora):
    return f"2026-11-03T{hora}{':00' if len(hora) == 5 else ''}-03:00"


def aceitar(sala):
    return {"action": "accept", "content": {"sala": sala}}


class ServidorTest(unittest.TestCase):
    # Um servidor por teste: as reservas de um nao aparecem no outro.
    def setUp(self):
        self.subir()

    def subir(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            porta = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{porta}/mcp"
        self.log = tempfile.TemporaryFile()
        self.processo = subprocess.Popen(
            [sys.executable, str(PASTA / "servidor.py")],
            env={**os.environ, "MCP_PORT": str(porta), "REQUEST_STATE_SECRET": SEGREDO},
            stdout=subprocess.DEVNULL,
            stderr=self.log,
        )
        self.addCleanup(self.log.close)
        self.addCleanup(self.processo.wait)
        self.addCleanup(self.processo.terminate)
        for _ in range(100):
            if self.processo.poll() is not None:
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

    def pedir_reserva(self, sala, inicio, fim, responsavel="Doc", **kw):
        args = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
        params = {"name": "reservar_sala", "arguments": args}
        return self.chamar("tools/call", params, **kw)

    def reservar(self, *args, **kw):
        return self.pedir_reserva(*args, **kw)[1]["result"]

    def pausar(self, sala="sala-garagem", inicio=h("14:00"), fim=h("15:00"), responsavel="Marty"):
        pedido = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
        r = self.reservar(**pedido)
        self.assertEqual(r["resultType"], "input_required")
        return pedido, next(iter(r["inputRequests"])), r["requestState"]

    def retomar(self, pausa, resposta, **trocas):
        pedido, chave, estado = pausa
        params = {
            "name": "reservar_sala", "arguments": pedido,
            "inputResponses": {chave: resposta}, "requestState": estado, **trocas,
        }
        return self.chamar("tools/call", {k: v for k, v in params.items() if v is not None})

    def assertNadaGravado(self, proximo="res-0003"):
        r = self.reservar("sala-aquario", h("09:00"), h("10:00"))
        self.assertEqual(r["structuredContent"]["reserva"], proximo)

    def alternativas(self, sala, inicio, fim):
        r = self.reservar(sala, inicio, fim)
        self.assertEqual(r["resultType"], "input_required")
        [pergunta] = r["inputRequests"].values()
        return pergunta["params"]["requestedSchema"]["properties"]["sala"]["enum"]

    def test_reserva_do_exemplo(self):
        exemplo = json.loads((PASTA.parent / "exemplos/wire/02-tools-call-livre.json").read_text())
        pedido = exemplo["request"]["body"]["params"]["arguments"]
        dados = {p: p.read_bytes() for p in (PASTA.parent / "dados").iterdir()}
        r = self.reservar(**pedido)
        esperado = exemplo["response"]["body"]["result"]
        for campo in ("content", "isError", "resultType", "structuredContent"):
            self.assertEqual(r.get(campo), esperado[campo])
        consulta = self.consultar("sala-aquario", h("09:30"), h("10:30"))["structuredContent"]
        self.assertEqual(consulta["conflitos"], [{
            "id": "res-0003", "inicio": h("09:00"), "fim": h("10:00"), "responsavel": "Doc",
        }])
        self.assertEqual(dados, {p: p.read_bytes() for p in (PASTA.parent / "dados").iterdir()})

    def test_recusa_nao_grava(self):
        for sala, inicio, fim, mensagem in (
            ("sala-delorean", h("09:00"), h("10:00"), "Sala inexistente: sala-delorean"),
            ("sala-aquario", h("10:00"), h("09:00"),
             "Intervalo invalido: fim deve ser posterior a inicio"),
            ("sala-aquario", h("07:00"), h("08:00"),
             "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"),
            ("sala-aquario", h("09:00"), h("12:00"),
             "Duracao acima do limite: a politica permite no maximo 2 horas"),
            ("sala-aquario", "2026-11-03T09:00:00", h("10:00"),
             "Data invalida: inicio deve estar em ISO 8601 com fuso horario"),
        ):
            with self.subTest(mensagem):
                r = self.reservar(sala, inicio, fim)
                self.assertIs(r["isError"], True)
                self.assertEqual(
                    r["content"][0]["text"], f"Error executing tool reservar_sala: {mensagem}")
        # o id mostra que nenhuma recusa gravou
        r = self.reservar("sala-aquario", h("09:00"), h("10:00"))
        self.assertEqual(r["structuredContent"]["reserva"], "res-0003")

    def test_reservas_encostadas(self):
        ids = [
            self.reservar("sala-porao", inicio, fim)["structuredContent"]["reserva"]
            for inicio, fim in (
                (h("09:00"), h("10:00")),
                (h("10:00"), h("11:00")),
                ("2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z"),
            )
        ]
        self.assertEqual(ids, ["res-0003", "res-0004", "res-0005"])
        r = self.reservar("sala-porao", h("11:30"), h("12:30"))
        self.assertEqual(r["resultType"], "input_required")

    def test_pedidos_simultaneos(self):
        with ThreadPoolExecutor(20) as executor:
            rs = list(executor.map(
                lambda _: self.reservar("sala-porao", h("09:00"), h("10:00")), range(20)))
        self.assertEqual(sum(r["resultType"] == "complete" for r in rs), 1)

    def test_pergunta_do_exemplo(self):
        arquivo = "exemplos/wire/03-tools-call-conflito-input-required.json"
        exemplo = json.loads((PASTA.parent / arquivo).read_text())
        r = self.reservar(**exemplo["request"]["body"]["params"]["arguments"])
        esperado = exemplo["response"]["body"]["result"]
        self.assertEqual(r["resultType"], "input_required")
        # a chave e livre: so o conteudo da pergunta precisa bater
        self.assertEqual(list(r["inputRequests"].values()), list(esperado["inputRequests"].values()))
        self.assertTrue(r["requestState"].startswith("v1."), "estado sem lacre")
        self.assertNotIn("isError", r)
        # o pedido em outro fuso tambem pergunta
        utc = ("2026-11-03T17:00:00Z", "2026-11-03T18:00:00Z")
        self.assertEqual(self.alternativas("sala-garagem", *utc), ["sala-fusca", "sala-mirante"])

    def test_alternativas(self):
        nove, dez, onze, doze = h("09:00"), h("10:00"), h("11:00"), h("12:00")
        self.reservar("sala-aquario", nove, dez)
        # porao, e o empate entre fusca e garagem sai por id; mirante fica fora pelo limite de 3
        self.assertEqual(
            self.alternativas("sala-aquario", nove, dez), ["sala-porao", "sala-fusca", "sala-garagem"])
        self.reservar("sala-porao", nove, dez)
        self.assertEqual(
            self.alternativas("sala-porao", nove, dez), ["sala-fusca", "sala-garagem", "sala-mirante"])
        # fusca ja tem reserva as 16h; aquario e porao sao menores
        self.assertEqual(
            self.alternativas("sala-fusca", h("16:00"), h("17:00")), ["sala-garagem", "sala-mirante"])
        self.reservar("sala-garagem", onze, doze)
        self.reservar("sala-fusca", onze, doze)
        self.assertEqual(self.alternativas("sala-garagem", onze, doze), ["sala-mirante"])
        # so encostar no intervalo nao tira a sala da lista
        self.assertEqual(
            self.alternativas("sala-garagem", h("14:00"), h("16:00")), ["sala-fusca", "sala-mirante"])

    def test_sem_alternativa(self):
        self.reservar("sala-mirante", h("11:00"), h("12:00"))
        for caps in ({"elicitation": {"form": {}}}, {}):
            r = self.reservar("sala-mirante", h("11:00"), h("12:00"), meta={**META, K_CAPS: caps})
            self.assertIs(r["isError"], True)
            self.assertEqual(
                r["content"][0]["text"],
                "Error executing tool reservar_sala: Sem alternativas disponiveis no intervalo")

    def test_capability(self):
        pedido = ("sala-garagem", h("14:00"), h("15:00"))
        for caps in ({}, {"elicitation": {"url": {}}}, {"sampling": {}}):
            with self.subTest(caps=caps):
                r = self.pedir_reserva(*pedido, meta={**META, K_CAPS: caps})
                self.recusado(r, -32021)
                self.assertEqual(
                    r[1]["error"]["data"], {"requiredCapabilities": {"elicitation": {"form": {}}}})
        for elicitation in ({"form": {}}, {"form": {}, "url": {}}, {}):
            with self.subTest(elicitation=elicitation):
                r = self.reservar(*pedido, meta={**META, K_CAPS: {"elicitation": elicitation}})
                self.assertEqual(r["resultType"], "input_required")
        # sem conflito, a capability nao e exigida
        r = self.reservar("sala-fusca", *pedido[1:], meta={**META, K_CAPS: {}})
        self.assertEqual(r["structuredContent"]["sala"], "sala-fusca")

    def test_pausa_nao_grava(self):
        pedido = ("sala-garagem", h("14:00"), h("15:00"))
        for _ in range(3):
            self.assertEqual(self.alternativas(*pedido), ["sala-fusca", "sala-mirante"])
        for sala in ("sala-fusca", "sala-mirante"):
            self.assertTrue(self.consultar(sala, *pedido[1:])["structuredContent"]["livre"])
        r = self.reservar("sala-aquario", h("09:00"), h("10:00"))
        self.assertEqual(r["structuredContent"]["reserva"], "res-0003")

    def test_retomada_do_exemplo(self):
        for arquivo, proximo in (("04-tools-call-retry", "res-0003"),
                                 ("11-tools-call-retry-recusa", "res-0004")):
            exemplo = json.loads((PASTA.parent / f"exemplos/wire/{arquivo}.json").read_text())
            params = exemplo["request"]["body"]["params"]
            esperado = exemplo["response"]["body"]["result"]
            [resposta] = params["inputResponses"].values()
            _, r, _ = self.retomar(self.pausar(**params["arguments"]), resposta)
            r = r["result"]
            # no exemplo 04 ja havia outra reserva, entao o id dele e o seguinte
            reserva = proximo if esperado["structuredContent"]["reservado"] else None
            dados = {**esperado["structuredContent"], "reserva": reserva}
            self.assertEqual((r["resultType"], r["isError"]), ("complete", False))
            self.assertEqual(r["structuredContent"], dados)
            self.assertEqual(json.loads(r["content"][0]["text"]), dados)
        r = self.consultar("sala-fusca", h("14:00"), h("15:00"))["structuredContent"]
        self.assertEqual([c["id"] for c in r["conflitos"]], ["res-0003"])

    def test_recusa(self):
        for acao in ("decline", "cancel"):
            _, r, _ = self.retomar(self.pausar(), {"action": acao})
            self.assertEqual((r["result"]["resultType"], r["result"]["isError"]), ("complete", False))
            self.assertIs(r["result"]["structuredContent"]["reservado"], False)
            self.assertEqual(r["result"]["structuredContent"]["motivo"], "recusado")
        self.assertNadaGravado()

    def test_resposta_invalida(self):
        pausa = self.pausar()
        for resposta in (
            aceitar("sala-aquario"), aceitar("sala-garagem"), aceitar("sala-delorean"),
            aceitar(None), aceitar(1), aceitar(["sala-fusca"]), aceitar({"id": "sala-fusca"}),
            {"action": "accept"}, {"action": "accept", "content": {}},
            {"action": "talvez"}, {}, "sala-fusca", [], {"roots": []},
        ):
            with self.subTest(resposta=resposta):
                self.recusado(self.retomar(pausa, resposta), -32602)
        boa = {pausa[1]: aceitar("sala-fusca")}
        for trocas in (
            {"inputResponses": {}}, {"inputResponses": {"outra": aceitar("sala-fusca")}},
            {"inputResponses": []}, {"inputResponses": None},
            {"requestState": None, "inputResponses": boa},
            {"requestState": None, "inputResponses": {}},
            {"requestState": ""}, {"requestState": 1}, {"requestState": "v1."},
        ):
            with self.subTest(trocas=trocas):
                self.recusado(self.retomar(pausa, aceitar("sala-fusca"), **trocas), -32602)
        # resposta sem estado, numa sala livre: nao vira um pedido novo
        livre = {"sala": "sala-aquario", "inicio": h("09:00"), "fim": h("10:00"), "responsavel": "Doc"}
        r = self.retomar((livre, *pausa[1:]), aceitar("sala-fusca"), requestState=None)
        self.recusado(r, -32602)
        self.assertNadaGravado()

    def test_estado_adulterado(self):
        pausa = self.pausar()
        pedido, chave, estado = pausa
        for i, letra in enumerate(estado):
            outro = estado[:i] + ("B" if letra == "A" else "A") + estado[i + 1:]
            self.recusado(self.retomar((pedido, chave, outro), aceitar("sala-fusca")), -32602)
        alfabeto = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for letra in alfabeto.replace(estado[-1], ""):
            outro = estado[:-1] + letra
            self.recusado(self.retomar((pedido, chave, outro), aceitar("sala-fusca")), -32602)
        for outro in (estado[:-1], estado + "A", estado + "="):
            self.recusado(self.retomar((pedido, chave, outro), aceitar("sala-fusca")), -32602)
        self.assertNadaGravado()

    def test_estado_expirado(self):
        pedido, chave, estado = self.pausar()
        codec = AESGCMRequestStateCodec([SEGREDO])
        conteudo = json.loads(codec.unseal(estado))
        validade = conteudo["exp"] - conteudo["iat"]
        self.assertTrue(5 * 60 <= validade <= 30 * 60, validade)
        vencido = codec.seal(json.dumps({**conteudo, "exp": time.time() - 1}).encode())
        self.recusado(self.retomar((pedido, chave, vencido), aceitar("sala-fusca")), -32602)
        # relacrado sem mudar a validade, o mesmo estado passa: so a expiracao o derrubou
        igual = codec.seal(json.dumps(conteudo).encode())
        _, r, _ = self.retomar((pedido, chave, igual), aceitar("sala-fusca"))
        self.assertEqual(r["result"]["structuredContent"]["reserva"], "res-0003")

    def test_argumentos_trocados(self):
        pausa = self.pausar()
        for campo, valor in (
            ("sala", "sala-porao"), ("inicio", h("13:00")), ("fim", h("15:30")), ("responsavel", "Biff"),
        ):
            with self.subTest(campo):
                args = {**pausa[0], campo: valor}
                self.recusado(self.retomar(pausa, aceitar("sala-fusca"), arguments=args), -32602)
        consulta = {"name": "consultar_disponibilidade"}
        self.recusado(self.retomar(pausa, aceitar("sala-fusca"), **consulta), -32602)
        self.assertNadaGravado()

    def test_escolhida_ocupada_na_pausa(self):
        pausa = self.pausar()
        self.reservar("sala-fusca", h("14:30"), h("15:30"))
        _, r, _ = self.retomar(pausa, aceitar("sala-fusca"))
        r = r["result"]
        self.assertEqual(r["resultType"], "input_required")
        [(chave, pergunta)] = r["inputRequests"].items()
        opcoes = pergunta["params"]["requestedSchema"]["properties"]["sala"]["enum"]
        self.assertEqual(opcoes, ["sala-mirante"])
        self.assertNotEqual(r["requestState"], pausa[2])
        nova = (pausa[0], chave, r["requestState"])
        self.recusado(self.retomar(nova, aceitar("sala-fusca")), -32602)
        _, r, _ = self.retomar(nova, aceitar("sala-mirante"))
        self.assertEqual(r["result"]["structuredContent"]["sala"], "sala-mirante")
        self.assertEqual(r["result"]["structuredContent"]["reserva"], "res-0004")
        # agora nao sobra nenhuma
        _, r, _ = self.retomar(nova, aceitar("sala-mirante"))
        self.assertIs(r["result"]["isError"], True)
        self.assertIn("Sem alternativas disponiveis no intervalo", r["result"]["content"][0]["text"])

    def test_reinicio_na_pausa(self):
        self.reservar("sala-porao", h("09:00"), h("10:00"), "Ocupante")
        original = self.pausar()
        sumiu = self.pausar("sala-porao", h("09:00"), h("10:00"), "Doc")
        self.processo.terminate()
        self.processo.wait()
        self.subir()
        _, r, _ = self.retomar(original, aceitar("sala-fusca"))
        dados = r["result"]["structuredContent"]
        self.assertEqual((dados["sala"], dados["responsavel"]), ("sala-fusca", "Marty"))
        # a sala original ficou livre com o reinicio, mas vale a escolhida
        r = self.consultar("sala-porao", h("09:00"), h("10:00"))
        self.assertTrue(r["structuredContent"]["livre"])
        _, r, _ = self.retomar(sumiu, aceitar("sala-garagem"))
        dados = r["result"]["structuredContent"]
        self.assertEqual((dados["sala"], dados["inicio"], dados["responsavel"]),
                         ("sala-garagem", h("09:00"), "Doc"))
        r = self.consultar("sala-porao", h("09:00"), h("10:00"))
        self.assertTrue(r["structuredContent"]["livre"])

    def test_estado_usado_duas_vezes(self):
        pausa = self.pausar()
        self.retomar(pausa, aceitar("sala-fusca"))
        _, r, _ = self.retomar(pausa, aceitar("sala-fusca"))
        self.assertEqual(r["result"]["resultType"], "input_required", "nao reserva em dobro")
        # limite conhecido: sem memoria no servidor, outra sala vira uma segunda reserva
        _, r, _ = self.retomar(pausa, aceitar("sala-mirante"))
        self.assertEqual(r["result"]["structuredContent"]["reserva"], "res-0004")

    def test_segredo_obrigatorio(self):
        for segredo in (None, "", "curto-e-secreto"):
            with self.subTest(segredo=segredo):
                env = {k: v for k, v in os.environ.items() if k != "REQUEST_STATE_SECRET"}
                if segredo is not None:
                    env["REQUEST_STATE_SECRET"] = segredo
                r = subprocess.run(
                    [sys.executable, str(PASTA / "servidor.py")],
                    env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 1)
                self.assertIn("Defina REQUEST_STATE_SECRET", r.stderr)
                self.assertNotIn("curto-e-secreto", r.stdout + r.stderr)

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
