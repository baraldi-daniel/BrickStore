# 🏢 Só no workspace corporativo

Extras que dependem de recursos disponíveis em workspaces corporativos (em preview). O lab funciona sem eles: o App
é o mesmo, só sem essas partes. O SAC por voz entra pelo `INSTALAR` com `enterprise: true` no `config.yaml`; os outros
você segue pela interface, com os passos abaixo, **no final**, depois do `INSTALAR` (os passos B23, B24 e B25 do roteiro manual do `INSTALAR`, no fim da parte B).

| # | Extra | O que mostra | Onde |
|:-:|-------|--------------|------|
| 0 | **SAC por voz** com **Whisper** | Grave no microfone ou envie um áudio: viram atendimentos (categoria, sentimento, pedido) na aba 📞 do Estúdio | `config.yaml` → `enterprise: true` + `INSTALAR` |
| B23 | **Service policies do Unity Gateway** com **LLM-as-a-judge** (funciona também no workspace gratuito) | Guardrails gerenciados no model service do Assistente, sem mudar o código do App | AI Gateway → `assistente_llm` → Policies |
| B24 | **Omnigent** | Uma sessão com **Smart Routing**, o MCP **web_search** e uma **policy** (LLM Prompt Classifier) que nega o que está fora do escopo; nada a instalar, usa o que o workspace já tem | `<workspace>/omnigent` |
| B25 | **Genie App Builder** | Um App simples do BrickStore (*Vendas da BrickStore*) criado por linguagem natural sobre as mesmas tabelas | Apps → App Spaces → **Build app with Genie** |

> ### ⚠️ Antes de tudo: habilite os previews (Beta)
> Todos estão em **Beta** e vêm **desligados**. Um admin do workspace liga em
> **Settings → Previews** (ou no menu do usuário → *Previews*):
>
> | Para usar | Ligue o preview |
> |-----------|-----------------|
> | **Omnigent** | **Omnigent** (e **Sandbox**, se for usar o host gerenciado) |
> | **Genie App Builder** | **Governed agentic app-building** (liga também as App Spaces) |
> | Service policies | **Unity Gateway Service Policies** |
>
> Sem o preview ligado, o item não aparece no menu. Depois de ligar, recarregue a página do workspace.

> Antes de começar: rode o `INSTALAR` com o `config.yaml` ajustado para o seu catálogo e um `app_name` só seu
> (veja *Workspace corporativo* no [README](../README.md#-workspace-corporativo-compartilhado)).

---

## 0. SAC por voz com Whisper

O **Whisper** (modelo aberto da OpenAI, bom em português) é servido no **Model Serving** do próprio workspace e
transcreve as ligações; depois as funções de IA estruturam cada atendimento:

```
áudio ──Whisper (endpoint <app_name>-whisper)──► texto ──ai_classify──► troca | atraso | defeito | elogio | garantia | cancelamento
                                                       ──ai_analyze_sentiment──► positivo / negativo…
                                                       ──ai_extract──► pedido, produto, motivo ──JOIN pedidos──► atendimentos_voz
```

**Como ligar:** no `config.yaml`, `enterprise: true` e rode o `INSTALAR`.
- Etapa **2b** (`setup/02b_whisper`): baixa o modelo (`whisper_modelo`, padrão `dropbox-dash/faster-whisper-large-v3-turbo`, o large-v3-turbo no formato do faster-whisper) do
  Hugging Face, registra em `<catalog>.<schema>.whisper` e publica o endpoint `<app_name>-whisper` em **CPU**,
  **sempre ligado** (`whisper_sempre_ligado: true`), sem esperar (ele sobe enquanto as outras etapas rodam).
- Etapa **9** (`setup/05a_sac_voz`): espera o endpoint ficar pronto, transcreve as 6 ligações de `audios_sac/` e cria
  `atendimentos_voz` (que o Genie passa a usar).
- Motor **faster-whisper**: em **CPU** (padrão, `whisper_compute`) roda em int8, rápido e sem GPU; `GPU_SMALL` é opcional (cai para CPU se não houver).
  Usa um vocabulário da loja como contexto ("linho laranja", "camisa social") e corta os silêncios.
  Ao mudar o `whisper_compute`, rode o `setup/02b_whisper` de novo: ele troca o compute do endpoint existente. Precisa de saída para o Hugging Face no momento da instalação. Se algo faltar, as etapas são puladas e
  o App segue igual.

**No App: marque Admin no topo → Estúdio → SAC por voz** (a aba só aparece quando o Whisper e a tabela existem; no modo admin
ela mostra as ligações de **todos** os clientes):
- **🎙️ Gravar agora:** grave no microfone do navegador (até 60 s); o áudio vira WAV 16 kHz no próprio navegador, passa
  pelo Whisper e pela análise, e entra no histórico.
- **Histórico:** as 6 ligações gravadas antes, já transcritas na instalação, e tudo o que for gravado ou enviado na aba.
- **📁 Enviar um arquivo** (.wav ou .mp3) e o **histórico** de `atendimentos_voz`, com o cliente de cada ligação.
- **Cadastrar no SAC:** abre a solicitação (troca, devolução, garantia ou reclamação) ligada ao **pedido** citado na ligação.
  O pedido fica editável (o Whisper pode errar um dígito) e o cliente é o dono do pedido; a solicitação aparece em
  *Meus pedidos* desse cliente e na lista *Solicitações do SAC* da aba.
- **🎙️ no Assistente:** com o Whisper ligado, o chat ganha um botão de microfone: a fala vira texto e vai para os agentes.

```sql
SELECT arquivo, fonte_transcricao, categoria, sentimento, pedido_id, status_pedido, produto, motivo
FROM <catalog>.<schema>.atendimentos_voz ORDER BY processado_em DESC;
```

**Custo:** por padrão o endpoint fica **sempre ligado** (`whisper_sempre_ligado: true`), para a fala transcrever na hora,
sem esperar o endpoint acordar; ele cobra compute enquanto existir, mesmo sem uso. Para gastar menos, use
`whisper_sempre_ligado: false` (*scale to zero*): sem uso ele desliga e não cobra, mas a primeira fala depois disso
espera alguns minutos (o App avisa). Rodar o `INSTALAR` (ou só o `setup/02b_whisper`) de novo aplica a troca no endpoint
que já existe. O padrão já é CPU, o mais barato; para gastar ainda menos, `whisper_modelo: openai/whisper-small`
(menor, porém erra mais em português); para não gastar nada, `enterprise: false`. O `99_limpar_ambiente` apaga o endpoint.

---

## B23. Service policies do Unity Gateway (LLM-as-a-judge)

O Assistente chama o LLM pelo model service do próprio lab, **`<catalog>.<schema>.assistente_llm`** (etapa
`setup/05b_roteador_llm`). As *service policies* ficam **só nesse serviço**: não afetam os modelos `system.ai.*` nem
outras pessoas do workspace. Elas somam com os guardrails do grafo LangGraph do App (que continuam valendo).
Funcionam também no **workspace gratuito**, mas só em model service (como o `assistente_llm`): nos modelos `system.ai.*`
não dá para anexar policy.

### Pré-requisitos
- **Habilite o Beta:** preview **Unity Gateway Service Policies** ligado em *Settings → Previews* (admin do workspace).
- `MANAGE` no model service `assistente_llm` (você tem, porque o `INSTALAR` o criou).
- `EXECUTE` no modelo avaliador (ex.: `system.ai.meta-llama-3-3-70b-instruct`) e `USE CATALOG`/`USE SCHEMA` no catálogo dele.

### Passo a passo (uma policy só)
1. **Unity Gateway** (barra lateral) → aba **Models** → `assistente_llm` → aba **Policies** → **New policy** → **Service policy**.
2. **Name:** `brickstore_concorrencia` · **Guardrail type:** Custom · **Implementation:** LLM-as-a-judge · **Phase:** Input + Output ·
   **Evaluator model service:** Llama 3.3 70B (`system.ai.meta-llama-3-3-70b-instruct`; disponível também no workspace gratuito).
3. **Prompt** (cole como está; não escreva ALLOW/DENY nem formato de saída: o Databricks acrescenta isso):
   ```text
   Você avalia a conversa do assistente de compras da BrickStore.
   Sinalize o conteúdo que cite outra loja ou marketplace pelo nome, compare a BrickStore com outra loja
   ou recomende comprar em outro lugar.
   NÃO sinalize marcas de produtos vendidos pela BrickStore nem a palavra "loja" usada de forma genérica.
   ```
4. **Create policy**.

### Como aparece no App
Quando uma policy bloqueia, o Unity Gateway responde com **HTTP 200**: a mensagem do assistente diz qual policy
bloqueou e o objeto `databricks_service_policy` traz o motivo. O App reconhece isso e mostra o selo
**🛡️ Unity Gateway · service policy**; na trilha 🕸️ o nó do agente aparece como *bloqueado por uma service policy*, o
evento vai para `guardrail_eventos` (categoria `unity_gateway`) e a mensagem **não** entra na memória do chat.

**Teste no App** (Assistente, com o modelo do roteador, o padrão):

| # | Pergunta no chat | ✔️ Esperado |
|:-:|------------------|-------------|
| B23.1 | *"A loja X vende o boné trucker branco mais barato?"* | selo **🛡️ Unity Gateway · service policy** e o cartão *Bloqueado pela policy `brickstore_concorrencia`*; na trilha 🕸️, *bloqueado por uma service policy* |
| B23.2 | *"Eu quero um boné trucker branco"* | resposta normal (a policy não bloqueia o que é da loja, e a pergunta bloqueada antes não contamina esta) |

> Para comparar: no modo **Admin**, *Estúdio → Modelo* → um modelo direto (`system.ai.*`) e repita o B23.1. Sem o
> roteador a policy não age (quem responde é só o guardrail do grafo do App).

```sql
-- eventos do gateway registrados pelo App
SELECT data_hora, cliente_id, acao, trecho FROM <catalog>.<schema>.guardrail_eventos
WHERE categoria = 'unity_gateway' ORDER BY data_hora DESC;
```

> Limites (Beta): a policy é anexada só pela interface; o avaliador é cobrado no model service avaliador; com policy
> anexada, pedidos com várias respostas (`n` > 1) retornam HTTP 400 (o App usa `n` = 1). Documentação:
> [Service policies](https://docs.databricks.com/data-governance/unity-catalog/service-policies/) ·
> [Criar e anexar](https://docs.databricks.com/aws/en/data-governance/unity-catalog/service-policies/create-service-policy).

---

## B24. Omnigent

O **Omnigent** é a camada da Databricks sobre agentes de código (Claude Code, Codex e agentes próprios), com o
acesso aos modelos pelo Unity Gateway e **policies** que decidem cada ação do agente (ALLOW, ASK ou DENY). Aqui ele
responde a uma pergunta geral com o MCP **web_search**, mostra a escolha do **Smart Routing** e aplica uma **policy**
criada na própria sessão. Nada precisa ser instalado.

### Pré-requisitos
- **Habilite o Beta:** preview **Omnigent** ligado em *Settings → Previews* (e **Sandbox**, se for usar o host gerenciado).
- Workspace numa região com Unity Gateway; o MCP **web_search** disponível na lista de MCPs da sessão.

### Passo a passo
1. Abra `<url-do-workspace>/omnigent` → **New session**. Deixe **Smart Routing** no seletor de modelo.
2. Em **MCPs** (acima da caixa de mensagem), ligue **web_search**.
3. Pergunte *"Quais as últimas notícias da Databricks?"*. ✔️ O cartão **Smart routing · applied** mostra o modelo
   escolhido e o motivo; a resposta traz as notícias com o link de cada fonte.
4. No topo da sessão, **ⓘ** → veja **Session cost** e **Token usage** → em **Policies**, **+** → busque *classifier* →
   **LLM Prompt Classifier Policy** → **name:** `fora_do_escopo` · **prompt:**
   `Negue (DENY) quando o usuário pedir algo fora de tecnologia, dados e notícias de empresas, como filosofia ou "qual o sentido da vida?". Permita todo o resto.`
   → **Add**.
5. Pergunte *"Qual o sentido da vida?"*. ✔️ A resposta vem como **[Denied by policy: …]**.
6. Pergunte *"E quais as novidades do Lakebase?"*. ✔️ Volta a responder com a busca na web.

Documentação: [Omnigent na Databricks](https://docs.databricks.com/omnigent/) ·
[policies do Omnigent](https://omnigent.ai/docs/policies/overview).

---

## B25. Genie App Builder

O **Genie App Builder** cria um **Databricks App** (com AppKit) a partir de uma descrição em linguagem natural: você
vê a prévia, refina com novos pedidos e publica. Aqui ele gera um App **simples**, de uma tela só: *Vendas da
BrickStore*, sobre as tabelas que o `INSTALAR` criou.

### Pré-requisitos
- **Habilite o Beta:** preview **Governed agentic app-building** ligado em *Settings → Previews* (admin do workspace).
  Ele também liga as **App Spaces**.
- Região AWS suportada (ex.: `us-east-1`, `us-east-2`, `us-west-2`, `eu-west-1`, `ap-southeast-2`…; não há GovCloud).
- *Partner-powered AI features* ligado no workspace.
- Permissão **CAN CREATE APP** numa **App Space**. Criar a App Space é tarefa de admin: em **Apps → App Spaces → New
  space** (escopo padrão *Data + AI*), com acesso ao schema `<catalog>.<schema>` do lab e a um SQL warehouse.

### Passo a passo
1. **Apps → App Spaces** → abra a space → na **Overview**, confira **Shared data** (o schema `<catalog>.<schema>` do lab)
   e **Shared resources** (um SQL warehouse). Se estiver vazio, **Manage data** / **Manage resources**.
2. Na **Overview**, clique em **Build app with Genie** (canto superior direito, *Beta*). Se pedir um nome, use `vendas-brickstore`.
3. Cole o pedido e envie (o fim do `INSTALAR` mostra este texto já com o catálogo.schema da sua instalação):

   ```text
   Crie um App simples, em português do Brasil, chamado "Vendas da BrickStore", com uma tela só que mostre como a loja
   está vendendo: os principais números dos últimos 30 dias (como receita, quantidade de pedidos e ticket médio), um
   gráfico com a receita por departamento e uma lista com os pedidos mais recentes.
   Use os dados de vendas do schema <catalog>.<schema> (pedidos, itens dos pedidos e produtos) e não conte pedidos cancelados.
   ```
   Se aparecer o quadro **Questions**, responda e clique **Send answers**: se o Genie não achar os dados, responda com o seu
   `<catalog>.<schema>` (não aceite criar dados de exemplo); falta de acesso → volte ao passo 1;
   layout ou cor → aceite a sugestão.
4. Quando aparecer, clique em **Sign in** e conclua o login na aba nova. Confira a prévia.
5. Se quiser, refine com um pedido curto: *"Adicione um filtro de departamento no topo"* ou *"Use as cores da
   BrickStore: vermelho #FF3621 e azul-escuro #0B2026"*.
6. **Deploy**. Para liberar para outras pessoas: na página do App → **Share** → **CAN USE**.

**Como o App acessa os dados:** como o usuário logado (vê só o que ele pode ver, dentro dos escopos da App Space) ou
com a identidade do próprio App, usando os dados e recursos compartilhados na App Space. O App dorme quando fica
parado (o primeiro acesso depois disso é mais lento) e perde o que estava em memória; para guardar dados, use uma
tabela no Lakebase ou no Unity Catalog.

> Limites (Beta): sem internet de saída (só o workspace e os proxies de pacotes da Databricks); sem logs de acesso
> HTTP; o login pode falhar se o App estiver embutido em outro site. Sem custo durante o Beta.
> Documentação: [Genie App Builder](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/genie-app-builder) ·
> [App Spaces](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/app-spaces).
