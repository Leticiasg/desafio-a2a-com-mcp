# A Ponte

Dois programas que reservam salas de reunião:

```text
cliente A2A  --HTTP-->  agente (7300)  --HTTP-->  servidor MCP (7301)
                        guarda a Task             conhece as salas
```

Quando a sala pedida está ocupada, o servidor MCP devolve uma pergunta com as salas livres. O agente pausa a Task, repassa a pergunta para quem pediu e só continua quando a resposta chega, em outro request. Não há LLM no caminho: o agente lê um pedido em formato fixo.

O enunciado está no [repositório original](https://github.com/devfullcycle/desafio-a2a-com-mcp).

## Como rodar

Você precisa do [uv](https://docs.astral.sh/uv/) e de um `python3` 3.10 ou mais novo para o validador. O `uv` baixa o Python 3.13 se ele não existir na máquina. As versões das bibliotecas estão travadas no `pyproject.toml` e no `uv.lock`.

```bash
git clone https://github.com/Leticiasg/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
uv sync --locked
```

No primeiro terminal, gere a chave e suba o servidor MCP. A chave fica só na variável de ambiente e precisa ter 32 bytes ou mais (sem ela, o servidor não sobe).

```bash
export REQUEST_STATE_SECRET="$(python3 -c "import secrets; print(secrets.token_hex(32))")"
uv run --locked servidor-mcp/servidor.py
```

O método, o id e o `traceparent` de cada request saem no stderr desse terminal. Se for reiniciar o servidor no meio de uma pausa, use o mesmo terminal e não gere outra chave, porque as pausas abertas só valem com a chave antiga.

No segundo, suba o agente:

```bash
uv run --locked agente/agente.py
```

No terceiro, rode o validador. Os dois programas precisam estar recém-iniciados, porque as reservas de uma execução mudam o resultado da seguinte.

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Os meus testes sobem os programas em portas livres, com uma chave temporária:

```bash
uv run --locked servidor-mcp/test_servidor.py
uv run --locked agente/test_cliente_mcp.py
uv run --locked agente/test_agente.py
```

Para mudar as portas, use `MCP_PORT` (padrão 7301) e `AGENTE_PORT` (padrão 7300). Se a porta do servidor mudar, avise o agente por `MCP_URL`, que por padrão é `http://127.0.0.1:7301/mcp`.

## Onde a ponte acontece

Na ida, o agente chama a tool com `allow_input_required=True`, e por isso recebe o `input_required` sem responder a ele ([`pedir_reserva`](agente/cliente_mcp.py#L106), em `agente/cliente_mcp.py`). [`ler_pergunta`](agente/cliente_mcp.py#L149) tira dali as alternativas e guarda o `requestState` fechado em uma `Pausa`. É em [`perguntar`](agente/agente.py#L127), em `agente/agente.py`, que a pausa fica presa à Task e o estado vira `TASK_STATE_INPUT_REQUIRED`.

Na volta, [`continuar`](agente/agente.py#L174) confere se a escolha está entre as alternativas e põe a Task em `TASK_STATE_WORKING`. [`responder_pausa`](agente/cliente_mcp.py#L116) repete o pedido original com um id novo, leva a resposta em `inputResponses` e devolve o `requestState` como chegou. Do lado do servidor, [`ler_retomada`](servidor-mcp/servidor.py#L167), em `servidor-mcp/servidor.py`, reconstrói o pedido a partir desse `requestState`.

## Decisões técnicas

O projeto usa Python 3.13 e o SDK oficial `mcp` 2.3.0. O lado A2A é JSON-RPC escrito direto em FastAPI, sem SDK.

### Como o requestState é protegido

O `requestState` passa pelas mãos do cliente, então o servidor não confia nele até conferir. O SDK o cifra e autentica com AES-256-GCM, usando uma chave derivada de `REQUEST_STATE_SECRET`. Trocar um caractere qualquer dá `-32602`. O estado também fica amarrado à tool e aos argumentos do pedido, e um retry com argumentos diferentes recebe o mesmo erro.

Ele vale 10 minutos. Como o pedido e as alternativas viajam dentro do estado, o servidor não guarda nada durante a pausa, e reiniciá-lo com a mesma chave não quebra a retomada.

O SDK faz essa pergunta sozinho se a tool usar `Resolve`, mas esse caminho recalcula tudo na volta. Se o servidor reiniciasse e a sala original ficasse livre, a reserva poderia sair na original, em vez da sala escolhida. Por isso montei a pergunta à mão.

No retry, o servidor só aceita estado e resposta juntos; se falta um dos dois, devolve `-32602` e não reserva. Se alguém ocupou a sala escolhida durante a pausa, ele pergunta de novo, com outro estado.

### Onde ficam as Tasks

As Tasks ficam na memória do agente, no dicionário `TASKS`. Cada uma guarda a própria pausa, e `publicar` lista um a um os campos que saem nas respostas, sem a pausa entre eles. Quando chegam várias respostas para a mesma Task, vale a primeira: a Task já está em `TASK_STATE_WORKING` quando a segunda chega, e o agente a recusa com `-32004`.

### Conversa entre o agente e o servidor

O servidor fecha o modo com sessão das versões antigas do MCP. O agente abre uma conexão por passo, chama `tools/list` antes de cada `tools/call` e usa o primeiro trace-id da Task em todos os requests, inclusive na continuação.

O cliente do SDK declara `form` e `url` juntos quando o agente informa que aceita elicitation. A linha está em `ClientSession._build_capabilities`, no arquivo `mcp/client/session.py`:

```python
types.ElicitationCapability(form=types.FormElicitationCapability(), url=types.UrlElicitationCapability())
```

O agente não sabe atender `url`, então declara só `form`. Fiz isso pelo parâmetro `dispatcher=`, que a documentação do SDK indica para mexer no que vai para a rede ([`Despachante`](agente/cliente_mcp.py#L83)). Do lado do servidor, o SDK anuncia `prompts` mesmo sem nenhum cadastrado, e deixei assim.

### Datas

O enunciado não define a mensagem para data inválida ou sem fuso. Usei `Data invalida: <campo> deve estar em ISO 8601 com fuso horario`. A janela é sempre calculada em -03:00, mesmo que o pedido venha em outro fuso.

### Spec A2A e exemplos

Segui os exemplos nos dois pontos em que eles diferem da spec A2A 1.0. Pela spec, o `GetTask` devolve a Task direto em `result`; no exemplo, ela vem em `result.task`. A spec também trata a falta do header `A2A-Version` como versão 0.3, e os exemplos falam 1.0 sem mandar o header.

### Limites conhecidos

O mesmo `requestState` pode ser usado duas vezes dentro dos 10 minutos. Se a segunda escolha for a mesma sala, o servidor pergunta de novo, mas se for outra ele cria uma segunda reserva. Para impedir isso, o servidor teria de guardar os estados já usados.

O agente espera 30 segundos por request e não repete sozinho. Se o tempo acaba ou a rede cai, a Task termina em `TASK_STATE_FAILED`, mas a reserva pode ter sido feita.

- As Tasks somem quando o agente reinicia, e não há limite de quantidade.
- A janela e a duração máxima estão no código do servidor. Mudar só o texto da política não muda a regra.
- O agente ignora o `historyLength`, um campo opcional do A2A, e devolve o histórico inteiro.

## Saída do validador

```text
trace-id desta execucao: 98715457c051791819d5b8588dc2a0ea
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
