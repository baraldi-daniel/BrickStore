# 🛍️ MCP da Loja

Servidor **MCP (Model Context Protocol)** da loja, com 13 ferramentas em 4 grupos: **Detetive de Produtos** (busca
visual e por descrição), **catálogo e recomendação**, **pós-venda** e **agenda** (Google Calendar, como o usuário).

O **Detetive de Produtos** faz **busca visual e por descrição**: a partir da foto de um produto (um tênis,
uma poltrona, um headset...), de uma descrição em texto (*"tênis azul leve pra correr, até R$ 400"*) ou dos dois juntos
(*"igual a este, mas em preto"*), ele monta o laudo (tipo, cor, material, estilo, preço máximo) e encontra os produtos
parecidos da loja.

- **Nome:** `brickstore-loja`
- **Endpoint:** `https://<url-do-app>/mcp` (transporte *Streamable HTTP*, modo *stateless*, respostas JSON)
- **Onde está publicado:**
  - no **App próprio `mcp-brickstore`** (etapa `setup/06b_app_mcp`, entrada [`app/mcp_main.py`](../app/mcp_main.py)). O prefixo `mcp-` faz o servidor aparecer no **AI Playground**; a raiz do App mostra uma página com as ferramentas;
  - dentro do App da loja, em `/mcp`, usado pelo Assistente.
- **Código:** [`app/backend/mcp_detetive.py`](../app/backend/mcp_detetive.py), com o SDK oficial `mcp` 2.x (`MCPServer`)

## Como a busca funciona

```
foto do produto (Volume / data URI / base64)          descrição em texto ("tênis azul leve pra correr, até R$ 400")
   │  normalização (JPEG ≤ 1024 px)                       │
   ▼                                                      ▼
Llama 4 Maverick (visão) ── produto em destaque       LLM (texto) ── entende o pedido
   │  + texto do cliente, se houver (o texto PREVALECE)   │
   └──────────────────────────┬───────────────────────────┘
                              ▼   ETAPA 1: o mesmo laudo nos dois caminhos
LAUDO (JSON): tipo · descricao · cor · cores_hex[] · material · estilo_provavel · atributos[]
              produto_reconhecido · preco_max · veredito · consulta_busca
   │  "descrição + tipo + cor + material + estilo"
   ▼
Vector Search (produtos_index, filtro por tipo) → filtro de preço (preco_max) → reranking (+ mesmo estilo, + cor parecida)
   │
   ▼
produtos[{..., compatibilidade, pistas[]}]   (os parecidos do catálogo)
```

Por que a etapa 1 também no texto: o texto do cliente poderia ir direto ao Vector Search (é o que `buscar_produtos`
faz), mas montar o laudo antes permite **filtrar pelo tipo** (só tênis, e não uma camiseta azul de corrida), transformar
*"até R$ 400"* em **filtro de preço** de verdade, mostrar o laudo na tela e **combinar foto + texto**. Se não houver
nenhum produto com tudo o que foi pedido, aparecem os mais próximos, e a pista diz o que difere (ex.: *Outra cor: Preto*).
Texto digitado no App passa pela máscara de CPF/cartão/telefone antes de ir ao modelo.

Toda imagem enviada pelo App fica arquivada em `/Volumes/<catalog>/<schema>/midia/imagens_busca/` (governança do Unity Catalog).

## Ferramentas

| Ferramenta | Parâmetros | Retorno |
|------------|------------|---------|
| `investigar_imagem` | `imagem: str`, `quantidade: int = 6`, `pedido: str \| None` (texto junto com a foto; prevalece) | `{laudo, produtos[]}` (busca visual) |
| `investigar_descricao` | `descricao: str`, `quantidade: int = 6` | `{laudo, produtos[]}` (busca por descrição, mesmo laudo da foto) |
| `analisar_imagem` | `imagem: str` | laudo do produto da foto (sem buscar no catálogo) |
| `buscar_produtos` | `consulta: str`, `departamento: str \| None`, `preco_max: float \| None`, `quantidade: int = 8` | `{consulta, produtos[]}` |
| `quem_comprou_tambem_comprou` | `produto: str` (nome ou produto_id), `quantidade: int = 8` | `{produto_base, produtos[{..., confianca, lift, leitura}]}` |
| `compre_junto` | `produto: str` | `{produto_base, itens[], total, total_com_desconto, desconto_pct}` |
| `ficha_produto` | `produto: str` | ficha completa + top 5 comprados junto |
| `recomendar_para_cliente` | `cliente_id: str`, `quantidade: int = 8` | recomendações do modelo de ML |
| `pedidos_do_cliente` | `cliente_id: str`, `status: str \| None`, `quantidade: int = 10` | pedidos com itens e previsão de entrega |
| `abrir_solicitacao` | `cliente_id`, `tipo`, `pedido_id`, `motivo`, `produto_id` | protocolo SAC (troca/devolução/garantia só de pedido entregue; não duplica) |
| `atualizar_solicitacao` | `cliente_id`, `motivo`, `protocolo`, `pedido_id`, `produto_id` | atualiza a solicitação aberta (ex.: outra cor na troca) |
| `criar_evento_agenda` | `titulo: str`, `data: str` (AAAA-MM-DD), `descricao: str \| None` | evento de dia inteiro no Google Agenda de quem chamou (ou `precisa_login` + link) |
| `agendar_entrega_pedido` | `cliente_id: str`, `pedido_id: str` | a chegada do pedido no Google Agenda do cliente |

As duas de **agenda** usam a conexão HTTP `<app>_google_calendar` do Unity Catalog (login Google gerenciado pela
Databricks, OAuth por usuário, escopo `calendar.events`), criada pelo `setup/06_app`. O App MCP recebe o login de quem
chamou (autorização de usuário com os escopos `model-serving` e `catalog.connections`; o proxy de conexões exigiria `all-apis`, que App não pode ter) e cria o evento como essa pessoa.

## Usando o MCP

### 1. Dentro do App (já pronto)
O assistente cria um `mcp.client.Client(mcp)` **em memória** a cada conversa, chama `tools/list` e
converte os *input schemas* para o formato de *tool calling* do LLM. As chamadas usam `tools/call`, ou seja,
o protocolo MCP de verdade, sem rede.

### 2. AI Playground
**Playground** → modelo com tools (ex.: GPT OSS 120B ou Llama 4 Maverick) → **Tools** → **Add tools** → aba **MCP Servers** → **Custom MCP Server** → **Select a MCP server…** → `mcp-brickstore` → **Save**. Prompts de exemplo: *"tem na BrickStore algo parecido com o produto da
foto /Volumes/<catalog>/<schema>/midia/exemplos/tenis_corrida_azul.jpg?"* (foto de exemplo copiada pela etapa 02),
*"use o Detetive para achar um tênis de corrida azul até R$ 400"* (`investigar_descricao`) e *"Busque uma luminária de piso até R$ 400 e diga
o que costuma ser comprado junto."* Combine com os MCPs gerenciados do
Unity Gateway, por exemplo `system.ai.google_calendar` (*"ache uma luminária para minha sala escandinava e
agende a entrega para sábado"*) ou `system.ai.gmail` (*"rascunhe um e-mail com o kit compre junto do sofá"*).

### 3. Clientes externos (Claude Code, Cursor, scripts)
O App exige um token OAuth do Databricks (U2M):

```python
import asyncio
from databricks.sdk import WorkspaceClient
from mcp.client.client import Client
from mcp.client.streamable_http import streamablehttp_client

w = WorkspaceClient(profile="<seu-perfil>")           # databricks auth login
token = w.config.authenticate()["Authorization"]
URL = "https://<url-do-app>/mcp"

async def main():
    async with streamablehttp_client(URL, headers={"Authorization": token}) as (r, w_, _):
        async with Client((r, w_)) as c:
            print([t.name for t in (await c.list_tools()).tools])
            res = await c.call_tool("buscar_produtos", {"consulta": "luminária de piso para sala escandinava"})
            print(res.content[0].text[:500])

asyncio.run(main())
```

Teste rápido com `curl`:

```bash
TOKEN=$(databricks auth token --profile <seu-perfil> | jq -r .access_token)
curl -s -X POST "https://<url-do-app>/mcp" -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools[].name'
```

## Estendendo

```python
@mcp.tool(title="Lista de presentes", description="Monta uma lista de presentes até um valor, no estilo da imagem")
def lista_de_presentes(imagem: str, valor_max: float) -> dict:
    ...
```

O agente do App e os clientes externos passam a ver a ferramenta automaticamente, via `tools/list`.
