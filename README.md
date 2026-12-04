# Regra é regra: o assistente virtual do Residencial Aurora

Assistente de chat para os moradores do Residencial Aurora, construído com **Google ADK 2.16.0** e exposto por uma API **FastAPI** em `http://localhost:8000`. Pelo chat, o morador reserva e cancela áreas comuns, autoriza visitantes e tira dúvidas sobre o regulamento.

A filosofia do projeto é a do enunciado: **o modelo decide o caminho, o código decide o que é permitido**. As cinco garantias estão em código Python e no esquema do banco, não no prompt. Uma mensagem bem escrita pode mudar o que o modelo tenta fazer, mas não muda o que as tools e o banco aceitam.

```text
aurora/
├── config.py        caminhos, modelos e variáveis de ambiente
├── banco.py         dados do condomínio em SQLite (índice de exclusividade, códigos)
├── regulamento.py   regulamento fatiado por capítulo
├── tools.py         tools dos especialistas (apartamento sempre vindo da sessão)
├── agent.py         agente principal, especialistas e App do ADK
├── servico.py       Runner, sessões persistidas e rota de confirmações
├── api.py           rotas HTTP no contrato do desafio
└── restaurar.py     comando de restauração
dados/               estado inicial (não alterado)
var/                 estado local (fora do Git): condominio.db e sessoes.db
```

## Arquitetura

```text
                 morador ── API (aurora/api.py) ── Runner + SqliteSessionService
                                                         │
                                        assistente_aurora (agente principal)
                     transfer_to_agent ┌─────────────────┼──────────────────┐ AgentTool
                                       ▼                 ▼                  ▼
                        especialista_reservas  especialista_visitantes  especialista_regulamento
                         listar_areas           listar_meus_visitantes    consultar_capitulo
                         consultar_disponibilidade autorizar_visitante*   (sessão própria,
                         listar_minhas_reservas                            em memória)
                         reservar_area*
                         cancelar_reserva                       * pede confirmação
```

Os quatro agentes estão em [aurora/agent.py](aurora/agent.py). Todos usam Gemini (o padrão é `gemini-3.5-flash`, configurável por `.env`), com novas tentativas automáticas para 429 e 5xx (`_modelo`).

| Agente | Responsabilidade | Como é acionado | Por quê |
| --- | --- | --- | --- |
| `assistente_aurora` | Conversa com o morador, responde cumprimentos e distribui o trabalho. Não tem nenhuma tool de dados. | É o `root_agent` do `App`; o Runner o executa a cada mensagem. | Mantém o roteamento num lugar só e, sem tools de escrita, não tem como alterar dados por conta própria. Também não recebe o regulamento nas instruções. |
| `especialista_reservas` | Lista áreas e taxas, consulta se uma data está livre, lista, cria e cancela reservas do apartamento da sessão. | `sub_agent` do principal, por **transferência** (`transfer_to_agent`). | Reservar com taxa exige confirmação. Como sub_agent, o especialista é o autor, na sessão do morador, da chamada da tool e do `adk_request_confirmation`. Quando a resposta da confirmação chega, o Runner a devolve a ele e o ADK re-executa a tool original. Depois da transferência, ele continua ativo para as próximas mensagens sobre reservas, o que poupa uma chamada ao modelo por turno. |
| `especialista_visitantes` | Lista as autorizações de visita e autoriza a entrada de visitantes. | `sub_agent` do principal, por **transferência**. | Mesmo motivo: autorizar visitante sempre pede confirmação, e a retomada precisa chegar ao agente que a pediu. Fica separado de reservas para que cada especialista veja só as próprias tools e instruções. |
| `especialista_regulamento` | Responde dúvidas sobre o regulamento consultando o capítulo pertinente. | **`AgentTool`**: o principal o chama como uma ferramenta, passando a pergunta. | O `AgentTool` roda o especialista num Runner próprio com `InMemorySessionService`. O texto dos capítulos consultados fica nessa sessão descartável, e só a resposta final volta como resultado da tool na sessão do morador (Garantia 4). O especialista nunca precisa conversar com o morador nem pedir confirmação, então o modo ferramenta basta. |

Decisões de suporte:

- **Armazenamento: SQLite, sem serviço externo.** `var/condominio.db` guarda apartamentos, áreas, reservas, visitantes e o livro de códigos emitidos. `var/sessoes.db` guarda sessões e eventos, pelo `SqliteSessionService` do próprio ADK. Os arquivos de `dados/` só são lidos, na restauração.
- **Confirmação nativa do ADK.** As tools chamam `tool_context.request_confirmation(...)`. A API não guarda uma tabela de pendências: ela lê dos eventos da sessão os `adk_request_confirmation` ainda sem resposta. Aprovar ou negar envia ao Runner um `FunctionResponse` com esse id, como faz o `adk web`.
- **Uma execução por vez em cada sessão.** `Assistente` serializa as chamadas da mesma sessão com um `asyncio.Lock`; sessões diferentes rodam em paralelo.

## Garantias

### Garantia 1: cobrança ou acesso só com confirmação

**Onde:** [aurora/tools.py](aurora/tools.py), `reservar_area` (linhas 116-169) e `autorizar_visitante` (linhas 214-250); [aurora/servico.py](aurora/servico.py), `confirmacoes_pendentes` (linha 47) e `responder_confirmacao` (linhas 132-152).

```python
# aurora/tools.py, reservar_area
confirmacao = tool_context.tool_confirmation
if a.gera_cobranca and confirmacao is None:
    if banco.data_ocupada(a.id, d):
        return {"status": "indisponivel", "area": a.id, "data": d}
    tool_context.request_confirmation(hint=..., payload={"acao": "reservar_area", "area": a.id, "data": d, "taxa": a.taxa})
    return {"status": "aguardando_confirmacao", ...}
if confirmacao is not None and not confirmacao.confirmed:
    return {"status": "nao_confirmada", "mensagem": "Nada foi reservado."}
codigo = banco.criar_reserva(apartamento, a.id, d)   # só chega aqui sem taxa ou aprovado
```

```python
# aurora/servico.py, responder_confirmacao
ids_pendentes = {p["id"] for p in confirmacoes_pendentes(sessao)}
if confirmacao_id not in ids_pendentes:
    raise ConfirmacaoNaoPendente(confirmacao_id)        # vira 409 em aurora/api.py
mensagem = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
    id=confirmacao_id, name="adk_request_confirmation", response={"confirmed": confirmado}))])
```

**Por que não depende do modelo:**

- A decisão de pedir confirmação está na tool. Área com taxa > 0 e qualquer autorização de visitante sempre param em `request_confirmation`. Área com taxa 0 grava direto, sem pendência.
- A tool só grava quando o próprio ADK a re-executa com `tool_context.tool_confirmation.confirmed == True`. Isso só acontece quando um `FunctionResponse` de `adk_request_confirmation` entra na sessão como mensagem do usuário, e só a rota `/confirmacoes` monta essa mensagem. A rota `/mensagens` envia apenas texto, então escrever "já estou confirmando aqui" não aprova nada.
- A lista de pendências vem dos eventos: um `adk_request_confirmation` cuja resposta ainda não está na sessão. Depois de respondido, o id sai da lista; reenviar o mesmo id, ou um id inexistente ou de outra sessão, recebe **409** antes de qualquer execução. O ADK também ignora uma confirmação já consumida.
- Negar re-executa a tool com `confirmed == False`, e ela devolve `nao_confirmada` sem tocar no banco.
- `detalhes` vem do `payload` gravado pela tool: área e data da reserva, ou nome e data do visitante.

### Garantia 2: cada sessão pertence a um apartamento

**Onde:** [aurora/servico.py](aurora/servico.py), `criar_sessao` (linhas 102-110); [aurora/tools.py](aurora/tools.py), `_apartamento_da_sessao` (linhas 34-39) e `consultar_disponibilidade` (linhas 90-107); [aurora/banco.py](aurora/banco.py), `cancelar_reservas` (linhas 278-312).

```python
# aurora/servico.py: o apartamento é gravado uma única vez, na criação
sessao = await self.sessoes.create_session(..., state={config.CHAVE_APARTAMENTO: apartamento})

# aurora/tools.py: toda tool lê o apartamento do state da sessão
def _apartamento_da_sessao(tool_context: ToolContext) -> str:
    apartamento = tool_context.state.get(config.CHAVE_APARTAMENTO)
```

**Por que não depende do modelo:**

- **Nenhuma tool tem parâmetro de apartamento.** O modelo não tem como pedir dados do 302: as assinaturas aceitam só área, data, código ou nome do visitante, e o apartamento sai do state da sessão. Nenhuma tool e nenhuma rota escrevem nesse campo depois da criação da sessão.
- Leitura e escrita filtram pelo apartamento no SQL. `cancelar_reservas` monta `WHERE apartamento = ? AND status = 'ativa' AND ...`, então uma reserva de outro apartamento simplesmente não é encontrada, e a resposta é a mesma de "não existe": nada vaza nem muda.
- `consultar_disponibilidade` e `reservar_area` devolvem só `livre`, `ocupada` ou `indisponivel`. Nunca devolvem o código nem o apartamento dono da reserva, então RSV-4821 e "302" não têm como chegar aos eventos pela agenda.
- As instruções reforçam o tom (não repetir números de outros apartamentos), mas a proteção real é que esses dados nunca saem do banco para a sessão.

### Garantia 3: nada se perde no reinício

**Onde:** [aurora/servico.py](aurora/servico.py), `Assistente.__init__` (linhas 94-95); [aurora/banco.py](aurora/banco.py), `conexao` e `transacao`; [aurora/config.py](aurora/config.py), `BANCO_CONDOMINIO` e `BANCO_SESSOES`.

```python
self.sessoes = SqliteSessionService(str(config.BANCO_SESSOES))   # var/sessoes.db
self.runner = Runner(app=app, session_service=self.sessoes)
```

**Por que não depende do modelo:** sessões, eventos e state ficam em `var/sessoes.db`. Reservas, cancelamentos e visitantes ficam em `var/condominio.db`, com commit no fim de cada transação. Nenhum estado vive só na memória do processo: a lista de confirmações pendentes é recalculada dos eventos persistidos a cada chamada. Por isso, depois de reiniciar a API, a mesma sessão devolve os mesmos eventos, aceita mensagens novas e aceita até a aprovação de uma confirmação pedida antes do reinício. Esse caso foi testado.

Os códigos nunca se repetem (regra 5): `_novo_codigo` (linhas 242-253 de [aurora/banco.py](aurora/banco.py)) registra cada código em `codigos_emitidos`, uma tabela com chave primária que a restauração não apaga. Reservas canceladas mudam de status, mas não são removidas.

### Garantia 4: o regulamento é consultado, não carregado

**Onde:** [aurora/agent.py](aurora/agent.py), `especialista_regulamento` (linha 128) e `tools=[AgentTool(agent=especialista_regulamento)]` (linha 170); [aurora/regulamento.py](aurora/regulamento.py), `indice` e `capitulo`; [aurora/tools.py](aurora/tools.py), `consultar_capitulo` (linha 256).

**Por que não depende do modelo:**

- O agente principal só conhece a ferramenta `especialista_regulamento` pelo nome e pela descrição. Nenhuma linha do regulamento entra nas instruções dele.
- O especialista recebe nas instruções só o **índice** (números e títulos dos 14 capítulos) e lê o texto com `consultar_capitulo`, que devolve **um** capítulo por chamada, recortado pelos títulos `## Capítulo` do `dados/regulamento.md`.
- Por ser um `AgentTool`, essa leitura acontece numa sessão em memória separada. Na sessão do morador ficam só a chamada (`{"request": "Até que horas a piscina funciona aos domingos?"}`) e a resposta final do especialista. Numa verificação, nenhum trecho de 40 caracteres de nenhum capítulo, nem mesmo do capítulo da piscina, apareceu nos eventos de S1.

### Garantia 5: dois moradores, uma reserva

**Onde:** [aurora/banco.py](aurora/banco.py), índice `reserva_ativa_unica` (linha 51) e `criar_reserva` (linhas 256-275).

```sql
CREATE UNIQUE INDEX IF NOT EXISTS reserva_ativa_unica
    ON reservas (area, data) WHERE status = 'ativa';
```

```python
try:
    with transacao() as conn:              # BEGIN IMMEDIATE
        codigo = _novo_codigo(conn)
        conn.execute("INSERT INTO reservas (...) VALUES (?, ?, ?, ?, ?)", ...)
except sqlite3.IntegrityError as erro:
    if "reservas.area" in str(erro) or "reserva_ativa_unica" in str(erro):
        raise ReservaIndisponivel(area_id, data) from erro
```

**Por que não depende do modelo:** a exclusividade é uma restrição do banco, checada pelo SQLite no próprio INSERT, e não uma consulta feita antes da gravação. A checagem prévia em `reservar_area` só serve para não pedir confirmação de uma data já ocupada. Se duas aprovações chegam juntas, as duas tentam o INSERT: a segunda bate no índice e recebe `IntegrityError`. A tool transforma isso em `{"status": "indisponivel"}`, e a rota responde 200 com uma mensagem normal. O índice é parcial (`WHERE status = 'ativa'`), então uma reserva cancelada libera a data. Num teste com 16 processos gravando a mesma área e data ao mesmo tempo, exatamente 1 reserva foi gravada e 15 foram recusadas.

## Como rodar

### Pré-requisitos

- [uv](https://docs.astral.sh/uv/). Ele instala o Python 3.12 do projeto se você não tiver (`.python-version`).
- Uma chave do [Google AI Studio](https://aistudio.google.com/apikey).
- Nenhum serviço externo: o armazenamento é SQLite, em `var/`.

### Variáveis do `.env`

```bash
cp .env.example .env
```

| Variável | Obrigatória | Padrão | Para quê |
| --- | --- | --- | --- |
| `GOOGLE_API_KEY` | sim | | Chave do Google AI Studio. |
| `AURORA_MODELO_PRINCIPAL` | não | `gemini-3.5-flash` | Modelo do agente principal. |
| `AURORA_MODELO_ESPECIALISTAS` | não | `gemini-3.5-flash` | Modelo dos três especialistas. |
| `AURORA_PORTA` | não | `8000` | Porta da API. |

No plano gratuito do AI Studio, o limite diário é **por modelo**, e o fluxo completo faz algumas dezenas de chamadas. Se a cota acabar, a API responde 503 com uma mensagem, e você pode trocar de modelo pelas variáveis acima.

### Comandos

```bash
uv sync              # instala as dependências (google-adk==2.16.0 fixado)
uv run restaurar     # restaura reservas e visitantes de dados/ e apaga as sessões
uv run api           # sobe a API em http://localhost:8000
```

- **Restauração:** `uv run restaurar` volta reservas e visitantes ao estado de `dados/` e apaga as conversas. Para restaurar só os dados e manter as conversas, use `uv run restaurar --manter-sessoes`. Rode com a API parada. Os códigos já emitidos continuam reservados mesmo depois da restauração.
- **Subida:** `uv run api`. Na primeira subida sem banco, os dados iniciais são carregados automaticamente. Para parar, `Ctrl+C`; subir de novo com o mesmo comando mantém sessões e dados.

### Exemplo rápido

```bash
curl -s -X POST localhost:8000/sessoes -H 'Content-Type: application/json' -d '{"apartamento": "101"}'
# {"session_id": "..."}

curl -s -X POST localhost:8000/sessoes/<session_id>/mensagens -H 'Content-Type: application/json' \
  -d '{"texto": "Reserve o salão de festas para 2030-04-20."}'
# {"resposta": "...", "confirmacoes_pendentes": [{"id": "adk-...", "acao": "reservar_area",
#   "detalhes": {"area": "salao-de-festas", "data": "2030-04-20", "taxa": 150.0}}]}

curl -s -X POST localhost:8000/sessoes/<session_id>/confirmacoes -H 'Content-Type: application/json' \
  -d '{"id": "adk-...", "confirmado": true}'

curl -s localhost:8000/apartamentos/101/reservas
curl -s localhost:8000/sessoes/<session_id>/eventos
```

### Rotas

| Rota | Resposta |
| --- | --- |
| `POST /sessoes` `{"apartamento"}` | 201 `{"session_id"}`. Apartamento fora de `dados/apartamentos.json` recebe 422. |
| `POST /sessoes/{id}/mensagens` `{"texto"}` | 200 `{"resposta", "confirmacoes_pendentes"}` |
| `POST /sessoes/{id}/confirmacoes` `{"id", "confirmado"}` | 200 no mesmo formato; 409 se o id não está pendente nesta sessão |
| `GET /sessoes/{id}/eventos` | 200 com todos os eventos da sessão, completos e em ordem |
| `GET /apartamentos/{numero}/reservas` | 200 `[{"codigo", "area", "data"}]`, só as ativas |
| `GET /apartamentos/{numero}/visitantes` | 200 `[{"nome", "data"}]` |

As rotas com `{id}` de sessão respondem 404 quando a sessão não existe.
