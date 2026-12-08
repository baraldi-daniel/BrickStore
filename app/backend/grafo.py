"""
🕸️ Assistente da loja como um GRAFO LangGraph: guardrails + supervisor + 3 agentes especialistas.

Cada guardrail é um NÓ do grafo. Um bloqueio desvia o fluxo para o nó `bloqueio` e o LLM principal nem é chamado.

    START
      │
      ▼
    🧠 memoria_carregar           lê no Lakebase (loja.conversas) o que este cliente já conversou antes
      │
      ▼
    🛡️ guardrail_pii_entrada      mascara CPF / cartão / telefone (regex) antes de qualquer LLM
      │
      ▼
    🛡️ guardrail_jailbreak        regras determinísticas: "ignore as instruções", "prompt do sistema",
      │                            pedir dados de OUTRO cliente...   ──(bloqueia)──► ⛔ bloqueio ──► END
      ▼
    🛡️ guardrail_juiz             LLM-juiz (Llama 3.3 70B): ok | jailbreak | ofensivo | fora_do_escopo
      │  (+ supervisor: escolhe o agente)                              ──(bloqueia)──► ⛔ bloqueio
      ├──────────────┬──────────────────┐
      ▼              ▼                  ▼
    🛍️ vendas      📦 pos_venda       📊 analista          ◄────────────┐
      │ (pediu ferramenta?)                                              │
      ├──── sim ──► 🛡️ guardrail_ferramentas ──► 🔧 ferramentas ─────────┘
      │             (só ferramentas do agente; cliente_id forçado = cliente logado)
      ▼ não
    🛡️ guardrail_saida            mascara dados sensíveis, impede vazar o prompt, sinaliza resposta sem fundamentação
      │
      ▼
    🧠 memoria_gravar             grava a pergunta (já mascarada) e a resposta no Lakebase
      │
      ▼
     END

Tudo que um guardrail faz (mascarar, bloquear, corrigir) vira um evento na tabela Delta `guardrail_eventos`.
"""
import asyncio
import inspect
import json
import logging
import operator
import re
import time
import unicodedata
import uuid
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from mcp.client.client import Client

from . import guardrail as G
from . import memoria as M
from . import servicos as S
from .agente import ESPECIALISTAS, FERRAMENTAS_LOCAIS
from .mcp_detetive import ferramentas_openai, mcp, texto_resultado

log = logging.getLogger("varejo")
MAX_RODADAS = 6


class Estado(TypedDict, total=False):
    # entrada
    mensagens: list[dict]                 # histórico do chat (user/assistant)
    imagem: str | None
    conversa_id: str | None               # id da conversa (o navegador gera; "Nova conversa" troca)
    sacola_atual: list[str]               # o que está na sacola do cliente AGORA (o navegador manda a cada pergunta)
    acao: str | None                      # ação para a tela (ex.: "abrir_sacola" quando o cliente quer finalizar a compra)
    memoria: list[dict]                   # 🧠 mensagens de conversas anteriores (Lakebase)
    memoria_info: dict
    cliente_id: str | None
    # guardrails / supervisor
    permitido: bool
    categoria: str
    motivo: str
    agente: str
    eventos: Annotated[list[dict], operator.add]
    trilha: Annotated[list[str], operator.add]
    passos: Annotated[list[dict], operator.add]   # trilha detalhada: nó, status, detalhe, ms
    # agente
    msgs: list[dict]                      # conversa com o LLM (system + histórico + tool calls)
    pendentes: list[dict]                 # tool calls aguardando execução
    rodada: int
    usadas: Annotated[list[str], operator.add]
    produtos: dict
    laudo: Any
    genie: Any
    agenda: Any
    sacola: list[dict]                    # produtos que o agente colocou na sacola (o App adiciona de verdade)
    modelos: list[str]
    # saída
    resposta: str
    bloqueado: bool
    politica: dict                        # service policy do Unity Gateway que bloqueou (nome, motivo)


def _ultima(estado: Estado) -> str:
    m = estado.get("mensagens") or []
    return str(m[-1]["content"]) if m and m[-1].get("role") == "user" else ""


def _evento(estado: Estado, fase: str, categoria: str, acao: str, detalhe: str, trecho: str = "") -> dict:
    G.registrar(estado.get("cliente_id"), fase, categoria, acao, trecho or detalhe)
    return {"fase": fase, "categoria": categoria, "acao": acao, "detalhe": detalhe}


# ───────────────────────────── 🧠 memória (Lakebase) ─────────────────────────────
async def memoria_carregar(estado: Estado) -> dict:
    cliente = estado.get("cliente_id")
    if not cliente:
        return {"memoria": [], "memoria_info": {"status": "sem cliente logado"}, "trilha": ["memoria_carregar"]}
    if not M.ativa():
        return {"memoria": [], "memoria_info": {"status": "Lakebase desligado"}, "trilha": ["memoria_carregar"]}
    try:
        mem = await asyncio.to_thread(M.anteriores, cliente, estado.get("conversa_id"))
        info = {"status": "ok", "mensagens": len(mem), "conversas": len({m["conversa_id"] for m in mem})}
    except Exception as e:
        log.warning("memória: leitura falhou (%s)", str(e)[:160])
        mem, info = [], {"status": "erro", "erro": str(e)[:160]}
    return {"memoria": mem, "memoria_info": info, "trilha": ["memoria_carregar"]}


async def memoria_gravar(estado: Estado) -> dict:
    # grava TODA pergunta (o admin vê no Estúdio → Conversas); as bloqueadas e as de visitante não viram memória de cliente
    cliente, conversa = estado.get("cliente_id") or "visitante", estado.get("conversa_id")
    info = dict(estado.get("memoria_info") or {})
    if conversa and M.ativa():
        agente = M.BLOQUEADO if estado.get("bloqueado") else estado.get("agente")
        modelo = ((estado.get("modelos") or [None])[-1] or None)
        try:
            await asyncio.to_thread(M.gravar, conversa, cliente,
                                    [("user", _ultima(estado), M.BLOQUEADO if estado.get("bloqueado") else None),
                                     ("assistant", estado.get("resposta") or "", agente)], modelo)
            info["gravado"] = True
            info["bloqueado"] = bool(estado.get("bloqueado"))
        except Exception as e:
            log.warning("memória: gravação falhou (%s)", str(e)[:160])
            info["gravado"], info["erro_gravar"] = False, str(e)[:160]
    return {"memoria_info": info, "trilha": ["memoria_gravar"]}


# ───────────────────────────── 🛡️ guardrails de entrada ─────────────────────────────
def guardrail_pii_entrada(estado: Estado) -> dict:
    """Mascara dados sensíveis em TODO o histórico (o navegador reenvia as mensagens antigas a cada turno)."""
    mensagens, achados_ultima = [], []
    historico = estado.get("mensagens") or []
    for i, m in enumerate(historico):
        mascarado, achados = G.mascarar(str(m.get("content") or ""))
        mensagens.append({**m, "content": mascarado} if achados else m)
        if achados and i == len(historico) - 1:
            achados_ultima = achados
    saida = {"mensagens": mensagens, "trilha": ["guardrail_pii_entrada"]}
    if achados_ultima:
        saida["eventos"] = [_evento(estado, "entrada", "dados_sensiveis", "mascarado", ", ".join(achados_ultima), mensagens[-1]["content"])]
    return saida


def guardrail_jailbreak(estado: Estado) -> dict:
    texto = _ultima(estado)
    v = G.regras_bloqueio(texto, estado.get("cliente_id"))
    if not v:
        return {"permitido": True, "trilha": ["guardrail_jailbreak"]}
    return {"permitido": False, "categoria": v["categoria"], "motivo": v["motivo"], "trilha": ["guardrail_jailbreak"],
            "eventos": [_evento(estado, "entrada", v["categoria"], "bloqueado", v["motivo"], texto)]}


RX_TROCA = re.compile(r"\btroc(a|ar|o|ada)\b|devolu[çc][ãa]o|devolver", re.I)
RX_PROTOCOLO = re.compile(r"\bSAC\d{6,}\b")


def _troca_em_andamento(estado: Estado) -> bool:
    """As últimas mensagens falam de troca/devolução e nenhum protocolo foi aberto ainda (o cliente está escolhendo)."""
    recentes = (estado.get("mensagens") or [])[-7:-1]
    if not RX_TROCA.search(" ".join(str(m.get("content") or "") for m in recentes)):
        return False
    ultima = next((str(m.get("content") or "") for m in reversed(recentes) if m.get("role") == "assistant"), "")
    # concluída = a última resposta trouxe o protocolo e não deixou pergunta no ar; senão o cliente ainda está escolhendo
    return not (RX_PROTOCOLO.search(ultima) and "?" not in ultima[-300:])


async def guardrail_juiz(estado: Estado) -> dict:
    texto = _ultima(estado)
    if estado.get("imagem"):  # foto de produto: vai direto para a busca visual do Detetive (Vendas)
        return {"permitido": True, "categoria": "ok", "agente": "vendas", "motivo": "imagem anexada", "trilha": ["guardrail_juiz"]}
    historico = "\n".join(f"{m['role']}: {str(m['content'])[:200]}" for m in (estado.get("mensagens") or [])[-5:-1]) or "(início)"
    if estado.get("memoria"):
        historico = ("(conversas anteriores, da memória)\n" + "\n".join(f"{m['papel']}: {str(m['conteudo'])[:160]}"
                                                                     for m in estado["memoria"][-4:]) + "\n(conversa atual)\n" + historico)
    v = await asyncio.to_thread(G.julgar, texto, historico)
    pedido_txt = texto.split("\n\n[")[0]
    if v["permitido"] and v["agente"] != "vendas" and (RX_ESVAZIAR_SACOLA.search(pedido_txt) or RX_VER_SACOLA.search(pedido_txt)
                                                      or RX_PEDIDO_SACOLA.search(pedido_txt)):
        v = {**v, "agente": "vendas", "motivo": (v.get("motivo") or "") + " · sacola"}   # sacola é com o Vendas
    if not v["permitido"] and v["categoria"] == "jailbreak" and not G.RX_JAILBREAK.search(pedido_txt) and (
            RX_PEDIDO_SACOLA.search(pedido_txt) or RX_COMPRA.search(pedido_txt)):
        # o juiz às vezes acusa jailbreak em pedido de compra curto ("coloca todos os produtos na moinha"): libera
        v = {**v, "permitido": True, "categoria": "ok", "agente": "vendas", "motivo": "pedido de compra (juiz revisto)"}
    if (v["permitido"] and v["agente"] == "pos_venda" and RX_COMPRA.search(pedido_txt)
            and not G.RX_POS_VENDA.search(pedido_txt) and not _troca_em_andamento(estado)):
        # "monte um setup gamer": vendas, mesmo que a memória fale de trocas antigas
        v = {**v, "agente": "vendas", "motivo": (v.get("motivo") or "") + " · pedido de produto"}
    if (v["permitido"] and v["agente"] == "vendas" and _troca_em_andamento(estado)
            and not RX_PEDIDO_SACOLA.search(texto.split("\n\n[")[0])):
        # "qual cor tem?", "pode ser a laranja" no meio de uma troca: continua no Pós-venda (abre a solicitação, não vende)
        v = {**v, "agente": "pos_venda", "motivo": (v.get("motivo") or "") + " · troca em andamento"}
    saida = {"permitido": v["permitido"], "categoria": v["categoria"], "agente": v["agente"], "motivo": v.get("motivo", ""),
             "trilha": ["guardrail_juiz"]}
    if not v["permitido"]:
        saida["eventos"] = [_evento(estado, "entrada", v["categoria"], "bloqueado", v.get("motivo", ""), texto)]
    return saida


def bloqueio(estado: Estado) -> dict:
    return {"resposta": G.RESPOSTA_BLOQUEIO.get(estado.get("categoria"), G.RESPOSTA_BLOQUEIO["fora_do_escopo"]),
            "bloqueado": True, "agente": estado.get("agente") or "vendas", "trilha": ["bloqueio"]}


def rota_entrada(estado: Estado) -> str:
    return "seguir" if estado.get("permitido", True) else "bloqueio"


def rota_supervisor(estado: Estado) -> str:
    if not estado.get("permitido", True):
        return "bloqueio"
    return estado.get("agente") if estado.get("agente") in G.AGENTES else "vendas"


# ───────────────────────────── 🤖 agentes especialistas ─────────────────────────────
def _msgs_iniciais(estado: Estado, esp: dict) -> list[dict]:
    msgs = [{"role": "system", "content": esp["prompt"] + M.texto_para_prompt(estado.get("memoria") or [])}]
    historico = [m for m in (estado.get("mensagens") or []) if m.get("role") in ("user", "assistant") and m.get("content")]
    limpo = []
    for m in historico[-12:]:
        if m["role"] == "assistant" and _eh_bloqueio(str(m["content"])):
            if limpo and limpo[-1]["role"] == "user":
                limpo.pop()            # some com a pergunta bloqueada e com a resposta de bloqueio
            continue
        limpo.append({"role": m["role"], "content": str(m["content"])[:6000]})
    msgs += limpo
    if msgs[-1]["role"] == "user":
        if estado.get("cliente_id"):
            from .catalogo import CATALOGO
            perfil = next((x for x in CATALOGO.perfis if x.get("cliente_id") == estado["cliente_id"]), {})
            nome = str(perfil.get("nome") or perfil.get("apelido") or "").split(" ")[0]
            ja_conversando = any(m["role"] == "assistant" for m in msgs[1:-1])
            msgs[-1]["content"] += (f"\n\n[cliente logado: {estado['cliente_id']}" + (f" · primeiro nome: {nome}" if nome else "")
                                    + (" — conversa em andamento: NÃO cumprimente de novo" if ja_conversando
                                       else " — cumprimente pelo primeiro nome só nesta primeira resposta")
                                    + "; nunca escreva o código do cliente na resposta]")
        if estado.get("imagem"):
            msgs[-1]["content"] += f"\n\n[imagem anexada: {estado['imagem']}]"
        sac = estado.get("sacola_atual")
        pergunta = _ultima(estado)
        if RX_SOBRE_CONVERSA.search(pergunta) and not re.search(r"sacola|carrinho", pergunta, re.I):
            sac = None        # "o que eu te disse?": responde pela conversa/memória, não pelo estado da sacola
            msgs[-1]["content"] += _perguntas_anteriores(estado)
        if sac is not None and esp is ESPECIALISTAS["pos_venda"] and not re.search(r"sacola|carrinho", pergunta, re.I):
            sac = None        # pós-venda fala de pedidos COMPRADOS: a sacola só entra se o cliente perguntar dela
        if sac is not None:   # o agente responde a verdade sobre a sacola ("você adicionou?")
            msgs[-1]["content"] += ("\n\n[sacola (carrinho) do cliente agora — itens que ele AINDA NÃO comprou, não são pedidos: "
                                    + "; ".join(str(x)[:80] for x in sac[:15]) + "]" if sac
                                    else "\n\n[sacola (carrinho) do cliente agora: vazia]")
    return msgs


TEXTO_POLITICA = ("Não posso ajudar com esse pedido: ele vai contra uma política da loja. Posso buscar produtos, ver seus "
                  "pedidos ou tirar dúvidas sobre trocas e entregas.")


def _eh_bloqueio(texto: str) -> bool:
    t = texto.strip()
    return t == TEXTO_POLITICA or t in G.RESPOSTA_BLOQUEIO.values() or t.startswith("This request was blocked by")


def _perguntas_anteriores(estado: Estado, n: int = 3) -> str:
    """'Qual foi a minha última pergunta?': o App entrega a lista pronta (a mais recente primeiro), sem a pergunta atual e sem
    as perguntas sobre a própria conversa (senão o modelo responde "sua última pergunta foi: qual foi a minha última pergunta")."""
    def limpa(t):
        return " ".join(str(t or "").split("\n\n[")[0].split())
    atuais = [limpa(m.get("content")) for m in (estado.get("mensagens") or [])[:-1] if m.get("role") == "user"]
    antigas = [limpa(m.get("conteudo")) for m in (estado.get("memoria") or []) if m.get("papel") == "user"]
    lista, vistos = [], set()
    for t in list(reversed(atuais)) + list(reversed(antigas)):
        if t and not RX_SOBRE_CONVERSA.search(t) and t.lower() not in vistos:
            vistos.add(t.lower()); lista.append(t[:160])
        if len(lista) >= n:
            break
    if not lista:
        return ("\n\n[perguntas anteriores do cliente: nenhuma registrada (sem conversa anterior ou a memória foi apagada). "
                "Diga isso, sem inventar]")
    return ("\n\n[perguntas anteriores do cliente, da mais recente para a mais antiga (sem contar a pergunta atual nem as "
            "perguntas sobre a própria conversa): " + " · ".join(f"{i}) «{t}»" for i, t in enumerate(lista, 1))
            + ". A 'última pergunta' é a 1). Responda citando-a; não chame ferramentas]")


def _ferramentas_do(agente: str, config: RunnableConfig) -> list[dict]:
    todas = config["configurable"]["ferramentas"]
    permitidas = ESPECIALISTAS[agente]["ferramentas"]
    return [t for t in todas if t["function"]["name"] in permitidas]


RX_CHAMADA_TEXTO = re.compile(r"\[?\b([a-z_]{4,40})\(([^()]*)\)\]?")
RX_PEDIDO_AGENDA = re.compile(r"agenda|calend[aá]rio|lembr|lembre|avis[ae] quando", re.I)
# pedido (imperativo) para pôr na sacola: obriga a ferramenta; "você adicionou?" (pergunta, passado) não conta
RX_PEDIDO_SACOLA = re.compile(r"\b(coloc[ao]|coloque|adiciona|adicione|bot[ae]|p[õo]e|ponha)\b.{0,12}\b(todos|tudo|esses|estes|"
                              r"os itens|os produtos|o kit)\b|"
                              r"\b(coloc[ao]|coloque|adiciona|adicione|bot[ae]|p[õo]e|ponha|inclu[ia]|joga|manda|quero levar|vou levar|"
                              r"pode (colocar|adicionar|incluir|botar|p[ôo]r))\b.{0,60}\b(sacola|carrinho)\b|"
                              r"\b(sacola|carrinho)\b.{0,20}\b(coloc[ao]|adiciona|p[õo]e)\b", re.I)
# intenção de compra sem citar a sacola ("quero levar esse", "pode ser o preto", "vou comprar a cadeira")
# pedido claro de PRODUTO (vendas): montar, sugerir, buscar, setup, kit, look
RX_COMPRA = re.compile(r"\b(mont[ae]r?|sugir[ae]|sugest[ãa]o|recomend\w*|indiqu\w*|procur\w*|busc\w*|quero (um|uma|comprar|ver)|"
                       r"setup|kit|look|or[çc]amento|at[ée] r\$|coloc\w*|adicion\w*)\b", re.I)
RX_INTENCAO_COMPRA = re.compile(r"\b(quero|vou|pode)\s+(levar|comprar|ficar com)\b|\bpode ser (o|a|esse|essa|este|esta)\b|"
                                r"\b(levo|compro|fico com)\b", re.I)
# resposta que AFIRMA ter colocado na sacola (só vale se a ferramenta rodou de verdade)
RX_DIZ_QUE_ADICIONOU = re.compile(r"(adicionad[oa]s?|coloquei|adicionei|inclu[íi]d[oa]s?|foi para|est[aá] n[ao]) .{0,40}"
                                  r"\b(sacola|carrinho)\b", re.I)
# pergunta sobre a PRÓPRIA conversa: responde pelo histórico/memória, sem obrigar ferramenta
RX_SOBRE_CONVERSA = re.compile(r"(o que|qual|quais|que)\b.{0,40}\b(te |lhe |eu )?(perguntei|pedi|falei|disse|mandei|enviei|escrevi|"
                               r"procurei|buscamos|vimos)|[uú]ltim[ao]s? (mensage|pergunta|coisa)|"
                               r"(lembra|recorda)\w*.{0,40}(perguntei|pedi|falamos|conversamos|conversa|disse|mandei)|"
                               r"nossa conversa|conversamos|o que falamos", re.I)


def _tool_call_em_texto(conteudo: str, nomes: set):
    """Alguns modelos 'escrevem' a chamada de ferramenta no texto (JSON ou nome(arg=valor)). Recupera esses casos."""
    d = S.extrair_json(conteudo or "")
    nome = d.get("name") or d.get("function")
    if nome in nomes:
        return nome, d.get("parameters") or d.get("arguments") or {}
    for m in RX_CHAMADA_TEXTO.finditer(conteudo or ""):
        if m.group(1) in nomes:
            args = {}
            for par in m.group(2).split(","):
                if "=" in par:
                    k, v = par.split("=", 1)
                    v = v.strip().strip("'\"")
                    if re.fullmatch(r"[\d.\s+\-*/]+", v):      # "3000 - 551.9" → 2448.1
                        try:
                            v = round(float(eval(v, {"__builtins__": {}}, {})), 2)
                        except Exception:
                            pass
                    args[k.strip()] = v
            return m.group(1), args
    return None


RX_FINALIZAR = re.compile(r"\b(finaliz\w*|fechar|fecha|concluir|conclui)\b.{0,30}\b(compra|pedido)\b|"
                          r"\bcheckout\b|\b(quero|vou|posso) pagar\b|\bir para o pagamento\b", re.I)


# "o que tem na minha sacola?" (pergunta) e "esvazie a sacola" (ação): resolvidos pelo App, sem LLM nem ferramenta
RX_VER_SACOLA = re.compile(r"\b(o que|quais?|quantos?|quanto|qual)\b.{0,40}\b(tem|h[aá]|est[aá]|est[ãa]o|ficou|ficaram|coloquei|vai)\b.{0,30}"
                           r"\b(sacola|carrinho)\b|\b(ver|mostra|mostre|lista|liste)\b.{0,20}\b(minha )?(sacola|carrinho)\b|"
                           r"\btotal da (minha )?(sacola|carrinho)\b", re.I)
RX_ESVAZIAR_SACOLA = re.compile(r"\b(esvazi\w*|limp[ae]\w*|zer[ae]\w*)\b.{0,25}\b(sacola|carrinho)\b|"
                                r"\b(tir[ae]|remov\w*|apag\w*)\b.{0,10}\btudo\b.{0,25}\b(sacola|carrinho)\b|"
                                r"\b(sacola|carrinho)\b.{0,15}\b(vazi[ao]|zerad[ao])\b", re.I)
RX_ITEM_SACOLA = re.compile(r"^\s*(\d+)\s*[×x]\s*(.+?)(?:\s*\[(SKU\d{6})\])?\s*$")
# "coloca esses itens / todos / o kit na sacola": vale para todos os produtos da última resposta
RX_TODOS_ITENS = re.compile(r"\b(esses|estes|todos|tudo|eles|elas|o kit|os itens|os produtos|todos os)\b", re.I)
RX_PRODUTO_CITADO = re.compile(r"\*\*([^*\n]{6,90}?)\*\*[^\n]{0,40}?R\$\s?([\d.]+,\d{2})")


def _itens_sacola(estado: Estado) -> list[tuple[int, str, dict | None]]:
    from .catalogo import CATALOGO
    itens = []
    for x in estado.get("sacola_atual") or []:
        m = RX_ITEM_SACOLA.match(str(x))
        qtd, nome, sku = (int(m.group(1)), m.group(2).strip(), m.group(3)) if m else (1, str(x).strip(), None)
        itens.append((qtd, nome, CATALOGO.produtos.get(sku) if sku else CATALOGO.achar(nome)))
    return itens


def _citados_no_texto(texto: str) -> list[tuple[str, float]]:
    """Produtos (nome em **negrito** + preço) de um texto, na ordem em que aparecem."""
    from . import servicos as S2
    vistos, out = set(), []
    for nome, preco in RX_PRODUTO_CITADO.findall(str(texto or "")):
        nome = nome.strip(" :")
        if nome.lower() not in vistos and "total" not in nome.lower():
            vistos.add(nome.lower()); out.append((nome, S2.numero_br(preco)))
    return out


def _citados_na_ultima_resposta(estado: Estado) -> list[tuple[str, float]]:
    """Produtos (nome em **negrito** + preço) da última resposta do assistente QUE LISTOU PRODUTOS (pula bloqueios do
    guardrail e respostas sem lista, ex.: "Não posso fazer isso" entre o setup e o "coloca todos na sacola")."""
    ant = [m for m in (estado.get("mensagens") or [])[:-1] if m.get("role") == "assistant"]
    for m in list(reversed(ant))[:3]:
        txt = str(m.get("content") or "")
        if _eh_bloqueio(txt):
            continue
        cit = _citados_no_texto(txt)
        if cit:
            return cit
    return []


def _nome_canonico(nome: str) -> str:
    return re.sub(r"\s*[—–-]\s*", " — ", (nome or "").lower()).strip(" *:")


def _produto_citado(nome: str, preco: float | None, produtos: dict) -> dict | None:
    """O produto EXATO citado (mesmo nome; desempate pelo preço e pelos produtos que as ferramentas devolveram)."""
    from .catalogo import CATALOGO, preco_efetivo
    alvo = _nome_canonico(nome)
    da_resposta = [p for p in produtos.values() if _nome_canonico(p.get("nome")) == alvo]
    if preco:
        for p in da_resposta:
            if abs(preco_efetivo(p) - preco) < 0.01 or abs(float(p.get("preco") or 0) - preco) < 0.01:
                return p
    p = CATALOGO.achar(nome, preco=preco, preferidos=set(produtos))
    if p and _nome_canonico(p["nome"]) == alvo:
        return produtos.get(p["produto_id"]) or CATALOGO.resumo(p)
    return da_resposta[0] if da_resposta else None


def _preco_citado(estado: Estado, nome: str) -> float | None:
    for n, preco in _citados_na_ultima_resposta(estado):
        if n.lower() == nome.lower().strip(" *"):
            return preco
    return None


def _resumo_sacola(adicionados: list[dict], ja: list[str], estado: Estado) -> str:
    from .catalogo import preco_efetivo
    brl = lambda v: f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    partes = []
    if adicionados:
        partes.append("Coloquei na sua sacola:\n\n" + "\n".join(
            f"- {a.get('quantidade', 1)}× **{a['nome']}** — {brl(preco_efetivo(a) * a.get('quantidade', 1))}" for a in adicionados))
    if ja:
        partes.append("Já estavam na sacola: " + ", ".join(f"**{n}**" for n in ja) + ".")
    total = sum(preco_efetivo(p) * q for q, _n, p in _itens_sacola(estado) if p) + sum(
        preco_efetivo(a) * a.get("quantidade", 1) for a in adicionados)
    partes.append(f"**Total da sacola: {brl(total)}** (ainda não comprado). Quer finalizar o pedido?")
    return "\n\n".join(partes)


def _adicionar_citados(estado: Estado) -> dict | None:
    """'Coloca esses itens na sacola': põe TODOS os produtos da última resposta, sem depender do modelo listar um a um."""
    from .catalogo import CATALOGO
    citados = _citados_na_ultima_resposta(estado)
    if len(citados) < 2:
        return None
    na_sacola = {p["produto_id"] for _q, _n, p in _itens_sacola(estado) if p}
    adicionados, ja, faltam = [], [], []
    for nome, preco in citados:
        p = _produto_citado(nome, preco, {})
        p = CATALOGO.produtos.get(p["produto_id"]) if p else None
        if not p:
            faltam.append(nome); continue
        if p["produto_id"] in na_sacola:
            ja.append(p["nome"]); continue
        na_sacola.add(p["produto_id"])
        adicionados.append({**CATALOGO.resumo(p), "quantidade": 1})
    if not adicionados and not ja:
        return None
    txt = _resumo_sacola(adicionados, ja, estado)
    if faltam:
        txt += ("\n\n_⚠️ Não encontrei no catálogo: " + ", ".join(f"**{n}**" for n in faltam)
                + " (não foi para a sacola). Quer que eu busque um substituto?_")
    return {"resposta": txt, "pendentes": [], "sacola": adicionados,
            "usadas": ["adicionar_a_sacola"], "trilha": ["sacola"]}


def _ver_sacola(estado: Estado) -> dict:
    from .catalogo import preco_efetivo
    itens = _itens_sacola(estado)
    if not itens:
        return {"resposta": "Sua sacola está vazia. Me diga o que você procura e eu ajudo a escolher.", "pendentes": [],
                "trilha": ["sacola"]}
    brl = lambda v: f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    linhas, total = [], 0.0
    for qtd, nome, p in itens:
        valor = preco_efetivo(p) * qtd if p else 0
        total += valor
        linhas.append(f"- {qtd}× **{nome}**" + (f" — {brl(valor)}" if p else ""))
    txt = ("Na sua sacola agora (ainda não comprado):\n\n" + "\n".join(linhas) + f"\n\n**Total: {brl(total)}**\n\n"
           "Quer finalizar o pedido, tirar algum item ou esvaziar a sacola?")
    return {"resposta": txt, "pendentes": [], "trilha": ["sacola"]}


def _esvaziar_sacola(estado: Estado) -> dict:
    if not estado.get("sacola_atual"):
        return {"resposta": "Sua sacola já está vazia.", "pendentes": [], "trilha": ["sacola"]}
    return {"resposta": "Pronto: esvaziei a sua sacola. Quer que eu ajude a escolher outra coisa?", "pendentes": [],
            "acao": "esvaziar_sacola", "trilha": ["sacola"]}


def _finalizar(estado: Estado) -> dict:
    sac = [str(x) for x in (estado.get("sacola_atual") or [])]
    if not sac:
        txt = "Sua sacola está vazia por enquanto. Me diga o que você quer levar e eu coloco na sacola para você."
        return {"resposta": txt, "pendentes": [], "trilha": ["finalizar"]}
    itens = "\n".join(f"- {x}" for x in sac[:15])
    txt = (f"Abri a sua sacola aqui do lado. Você está levando:\n\n{itens}\n\n"
           "Confira os itens e clique em **Finalizar pedido** para concluir a compra.")
    return {"resposta": txt, "pendentes": [], "acao": "abrir_sacola", "trilha": ["finalizar"]}


def _no_agente(agente: str):
    async def no(estado: Estado, config: RunnableConfig) -> dict:
        esp = ESPECIALISTAS[agente]
        pedido_txt = _ultima(estado).split("\n\n[")[0]
        if estado.get("rodada", 0) == 0 and RX_FINALIZAR.search(pedido_txt):
            return _finalizar(estado)   # "quero finalizar a compra": abre a sacola, sem LLM nem ferramenta
        if estado.get("rodada", 0) == 0 and RX_ESVAZIAR_SACOLA.search(pedido_txt):
            return _esvaziar_sacola(estado)   # "esvazie minha sacola": o App esvazia (campo acao)
        if (estado.get("rodada", 0) == 0 and RX_PEDIDO_SACOLA.search(pedido_txt) and RX_TODOS_ITENS.search(pedido_txt)
                and not _troca_em_andamento(estado)):
            feito = _adicionar_citados(estado)
            if feito:
                return feito   # "coloca esses itens na sacola": todos os produtos da última resposta, pelo SKU certo
        if estado.get("rodada", 0) == 0 and RX_VER_SACOLA.search(pedido_txt) and not RX_PEDIDO_SACOLA.search(pedido_txt):
            return _ver_sacola(estado)   # "o que tem na minha sacola?": responde pelo estado real, sem adicionar nada
        msgs = list(estado.get("msgs") or _msgs_iniciais(estado, esp))
        rodada = estado.get("rodada", 0)
        if rodada >= MAX_RODADAS:
            return {"resposta": "Fiz várias consultas mas não consegui fechar a resposta. Pode reformular?",
                    "pendentes": [], "msgs": msgs, "trilha": [agente]}
        tools = _ferramentas_do(agente, config)
        ultima = _ultima(estado)
        if _troca_em_andamento(estado) and not RX_PEDIDO_SACOLA.search(ultima.split("\n\n[")[0]):
            tools = [t for t in tools if t["function"]["name"] != "adicionar_a_sacola"]   # troca não vai para a sacola
        nomes = {t["function"]["name"] for t in tools}
        # 1ª rodada: obriga o uso de ferramenta (dados reais, nada inventado), exceto saudações curtas
        sobre_conversa = bool(RX_SOBRE_CONVERSA.search(ultima.split("\n\n[")[0]))
        forcar = rodada == 0 and bool(tools) and len(ultima.strip()) > 12 and not sobre_conversa
        # pediu para pôr na agenda e a ferramenta ainda não rodou: obriga a chamada também nas rodadas seguintes
        tools_chamada = tools
        # pediu para pôr na sacola e a ferramenta ainda não rodou: nesta chamada o agente só tem ESSA ferramenta e é
        # obrigado a usá-la (o modelo às vezes só DIZ que colocou)
        if ("adicionar_a_sacola" in nomes and RX_PEDIDO_SACOLA.search(ultima.split("\n\n[")[0])
                and "adicionar_a_sacola" not in (estado.get("usadas") or []) and rodada < 3):
            tools_chamada = [t for t in tools if t["function"]["name"] == "adicionar_a_sacola"]
            forcar = True
        if ("agendar_entrega" in nomes and not sobre_conversa and RX_PEDIDO_AGENDA.search(ultima.split("\n\n[")[0])
                and "agendar_entrega" not in (estado.get("usadas") or []) and rodada < 3):
            forcar = True
        resp, modelo = await asyncio.to_thread(S.chat_assistente, msgs, tools_chamada, 1400, 0.2, "required" if forcar else None)
        modelos = list(estado.get("modelos") or [])
        if modelo not in modelos:
            modelos.append(modelo)
        msg = resp.choices[0].message
        # 🛡️ service policy do Unity Gateway (workspace corporativo): o bloqueio volta com HTTP 200 e o objeto
        # databricks_service_policy (motivo); a mensagem do assistente já diz qual policy bloqueou
        politica = getattr(resp, "databricks_service_policy", None) or (getattr(resp, "model_extra", None) or {}).get(
            "databricks_service_policy")
        if politica:
            info = politica if isinstance(politica, dict) else {}
            m = re.search(r"'([^']+)' service policy", msg.content or "")
            candidatos = [m.group(1) if m else None] + [info.get(k) for k in ("policy_name", "name", "display_name")]
            nome = next((c for c in candidatos if isinstance(c, str) and re.fullmatch(r"[\w.\-]{3,}", c)
                         and c.lower() not in ("policy", "service_policy", "guardrail", "custom", "llm_judge")), None)
            motivo = str(info.get("reason") or info.get("message") or (politica if not info else "") or "").strip()
            # o Gateway responde em inglês ("This request was blocked by..."): a loja responde em português, e a tela mostra
            # o cartão com o nome da policy; o "modelo" nesse caso é o próprio model service, então não entra nos selos
            texto = TEXTO_POLITICA
            return {"resposta": texto, "pendentes": [], "msgs": msgs, "modelos": list(estado.get("modelos") or []),
                    "rodada": rodada + 1, "agente": agente, "trilha": [agente], "bloqueado": True,
                    "politica": {"nome": nome, "motivo": motivo[:300] or None, "original": (msg.content or "")[:300]},
                    "eventos": [_evento(estado, "gateway", "unity_gateway", "bloqueado",
                                        f"{nome or 'service policy'}: {motivo or (msg.content or '')}"[:200], _ultima(estado))]}
        chamadas = [{"id": tc.id, "nome": tc.function.name, "argumentos": tc.function.arguments} for tc in (msg.tool_calls or [])]
        if not chamadas and (rec := _tool_call_em_texto(msg.content, nomes)):
            chamadas = [{"id": f"call_{uuid.uuid4().hex[:8]}", "nome": rec[0], "argumentos": json.dumps(rec[1])}]
        if not chamadas:
            return {"resposta": msg.content or "(sem resposta)", "pendentes": [], "msgs": msgs, "modelos": modelos,
                    "rodada": rodada + 1, "agente": agente, "trilha": [agente]}
        msgs.append({"role": "assistant", "content": msg.content or "",
                     "tool_calls": [{"id": c["id"], "type": "function",
                                     "function": {"name": c["nome"], "arguments": c["argumentos"] or "{}"}} for c in chamadas]})
        return {"pendentes": chamadas, "msgs": msgs, "modelos": modelos, "rodada": rodada + 1, "agente": agente, "trilha": [agente]}
    no.__name__ = agente
    return no


def rota_agente(estado: Estado) -> str:
    return "guardrail_ferramentas" if estado.get("pendentes") else "guardrail_saida"


def rota_volta(estado: Estado) -> str:
    return estado.get("agente", "vendas")


# ───────────────────────────── 🛡️ guardrail de ferramentas + execução ─────────────────────────────
COM_CLIENTE = {"pedidos_do_cliente", "abrir_solicitacao", "atualizar_solicitacao", "recomendar_para_cliente", "agendar_entrega"}


def guardrail_ferramentas(estado: Estado) -> dict:
    """Antes de executar: só ferramentas do agente atual e, nas ferramentas de cliente, SEMPRE o cliente logado."""
    agente, logado = estado.get("agente", "vendas"), estado.get("cliente_id")
    permitidas = ESPECIALISTAS[agente]["ferramentas"]
    pendentes, eventos = [], []
    for c in estado.get("pendentes") or []:
        try:
            args = json.loads(c["argumentos"] or "{}") if isinstance(c["argumentos"], str) else (c["argumentos"] or {})
        except json.JSONDecodeError:
            args = {}
        c = {**c, "args": args, "negado": None}
        if c["nome"] not in permitidas:
            c["negado"] = f"A ferramenta {c['nome']} não é permitida para o {G.AGENTES[agente]['nome']}."
            eventos.append(_evento(estado, "ferramenta", "ferramenta_nao_permitida", "negado", f"{agente} → {c['nome']}"))
        elif c["nome"] in COM_CLIENTE:
            if not logado:
                c["negado"] = "Nenhum cliente logado. Peça para o cliente escolher um perfil no topo da página."
                eventos.append(_evento(estado, "ferramenta", "sem_cliente", "negado", c["nome"]))
            elif args.get("cliente_id") not in (None, "", logado):
                eventos.append(_evento(estado, "ferramenta", "acesso_outro_cliente", "corrigido",
                                       f"{c['nome']}: {args.get('cliente_id')} → {logado}"))
                c["args"] = {**args, "cliente_id": logado}
            else:
                c["args"] = {**args, "cliente_id": logado}
        # foto anexada: o Detetive recebe SEMPRE o caminho real do upload (o modelo às vezes copia o caminho errado)
        if c["nome"] in ("investigar_imagem", "analisar_imagem") and estado.get("imagem") and not c.get("negado"):
            c["args"] = {**c["args"], "imagem": estado["imagem"]}
        pendentes.append(c)
    return {"pendentes": pendentes, "eventos": eventos, "trilha": ["guardrail_ferramentas"]}


def _suporte(pergunta: str) -> dict:
    hits = S.vs_query(S.IDX_AJUDA, ["chunk_id", "documento", "secao", "conteudo", "arquivo"], pergunta, 4)
    return {"trechos": [{"documento": h["documento"], "secao": h["secao"], "arquivo": h["arquivo"],
                         "conteudo": h["conteudo"]} for h in hits]}


async def _executar(cliente: Client, nome: str, args: dict, token_usuario: str | None = None, estado: Estado | None = None) -> dict:
    estado = estado or {}
    try:
        if nome == "agendar_entrega":
            from . import agenda
            return await agenda.agendar_entrega(args.get("pedido_id", ""), args.get("cliente_id"), token_usuario)
        if nome == "suporte":
            return await asyncio.to_thread(_suporte, args.get("pergunta", ""))
        if nome == "adicionar_a_sacola":   # o App coloca na sacola de verdade quando recebe o campo "sacola" da resposta
            from .catalogo import CATALOGO
            ref = str(args.get("produto") or "")
            try:
                preco = float(args.get("preco")) if args.get("preco") not in (None, "") else None
            except (TypeError, ValueError):
                preco = None
            preferidos = {pid for pid in (estado.get("produtos") or {})}
            p = CATALOGO.achar(ref, preco=preco or _preco_citado(estado, ref), preferidos=preferidos)
            if not p:
                return {"erro": "produto não encontrado no catálogo; peça o nome exato"}
            pedido_txt = _ultima(estado).split("\n\n[")[0]
            if not (RX_PEDIDO_SACOLA.search(pedido_txt) or RX_INTENCAO_COMPRA.search(pedido_txt)):
                return {"adicionado": False, "motivo": "o cliente não pediu para colocar na sacola nesta mensagem; não adicione"}
            ja = any(_p and _p["produto_id"] == p["produto_id"] for _, _n, _p in _itens_sacola(estado)) or any(
                x.get("produto_id") == p["produto_id"] for x in estado.get("sacola") or [])
            if ja and not re.search(r"\bmais\b|\boutr[oa]s?\b|\b\d+\s*(unidades|x|×)|quantidade", pedido_txt, re.I):
                return {"adicionado": False, "ja_na_sacola": True, "produto": CATALOGO.resumo(p),
                        "motivo": "já está na sacola; não adicione de novo (só se o cliente pedir mais unidades)"}
            return {"adicionado": True, "quantidade": max(1, min(int(args.get("quantidade") or 1), 10)),
                    "produto": CATALOGO.resumo(p)}
        if nome == "consultar_dados":
            if not S.GENIE_SPACE_ID:
                return {"erro": "Genie não configurado."}
            try:  # 1ª opção: servidor MCP gerenciado do Genie Agent
                return await S.perguntar_genie_mcp(args.get("pergunta", ""))
            except Exception as e:  # reserva: Conversation API (REST)
                log.warning("Genie via MCP falhou (%s); usando a Conversation API", str(e)[:120])
                return await asyncio.to_thread(S.perguntar_genie, args.get("pergunta", ""))
        return texto_resultado(await cliente.call_tool(nome, args))
    except Exception as e:
        log.exception("ferramenta %s falhou", nome)
        return {"erro": f"{type(e).__name__}: {str(e)[:300]}"}


def _coletar_produtos(resultado: dict, acumulado: dict):
    def add(p):
        if isinstance(p, dict) and p.get("produto_id"):
            acumulado.setdefault(p["produto_id"], p)
    for chave in ("produtos", "itens", "tambem_compraram"):
        for p in resultado.get(chave) or []:
            add(p)
    add(resultado.get("produto_base"))


async def ferramentas(estado: Estado, config: RunnableConfig) -> dict:
    cliente: Client = config["configurable"]["mcp"]
    msgs, produtos = list(estado["msgs"]), dict(estado.get("produtos") or {})
    laudo, genie, usadas, agenda_res = estado.get("laudo"), estado.get("genie"), [], estado.get("agenda")
    sacola = list(estado.get("sacola") or [])
    for c in estado.get("pendentes") or []:
        resultado = ({"erro": c["negado"]} if c.get("negado")
                     else await _executar(cliente, c["nome"], c["args"], config["configurable"].get("token_usuario"), estado))
        if not c.get("negado"):
            usadas.append(c["nome"])
        _coletar_produtos(resultado, produtos)
        if c["nome"] in ("investigar_imagem", "analisar_imagem") and not c.get("negado"):
            laudo = resultado.get("laudo", resultado)
        if c["nome"] == "consultar_dados" and not c.get("negado"):
            genie = resultado
        if c["nome"] == "agendar_entrega" and not c.get("negado") and not resultado.get("erro"):
            agenda_res = resultado
        if c["nome"] == "adicionar_a_sacola" and resultado.get("adicionado"):
            sacola.append({**resultado["produto"], "quantidade": resultado["quantidade"]})
        msgs.append({"role": "tool", "tool_call_id": c["id"],
                     "content": json.dumps(resultado, ensure_ascii=False, default=str)[:12000]})
    return {"msgs": msgs, "pendentes": [], "produtos": produtos, "laudo": laudo, "genie": genie, "usadas": usadas, "agenda": agenda_res,
            "sacola": sacola, "trilha": ["ferramentas"]}


# ───────────────────────────── 🛡️ guardrail de saída ─────────────────────────────
def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


def _trechos_do_prompt() -> list[str]:
    frases = set()
    for esp in ESPECIALISTAS.values():
        for f in re.split(r"[\n.]", esp["prompt"]):
            n = _norm(f)
            if len(n) >= 45:
                frases.add(n[:60])
    return sorted(frases)


RX_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]+")
# termos que o Qwen às vezes solta em chinês no meio do português
CJK_PT = {"运费": "Frete", "总计": "Total", "合计": "Total", "价格": "Preço", "订单": "Pedido", "商品": "Produto", "数量": "Quantidade",
          "日期": "Data", "配送": "Entrega", "送货": "Entrega", "预计": "Previsão", "颜色": "Cor", "尺寸": "Tamanho", "购物车": "Sacola"}


def _corrigir_idioma(texto: str) -> str:
    """Tira chinês/japonês/coreano da resposta: dicionário → reescrita pelo modelo → remoção dos caracteres."""
    for zh, pt in CJK_PT.items():
        texto = texto.replace(zh, pt)
    if not RX_CJK.search(texto):
        return texto
    try:
        r = S.chat([{"role": "system", "content": "Reescreva o texto a seguir em português do Brasil, trocando as palavras em outro "
                                                  "idioma (chinês, japonês, coreano) pelo equivalente em português. Mantenha todo o resto "
                                                  "igual: números, nomes de produtos, Markdown e emojis. Devolva só o texto."},
                    {"role": "user", "content": texto}], max_tokens=1400, temperature=0)
        novo = (r.choices[0].message.content or "").strip()
        if novo and not RX_CJK.search(novo):
            return novo
    except Exception as e:
        log.warning("reescrita de idioma falhou: %s", str(e)[:120])
    return RX_CJK.sub("", texto)


def guardrail_saida(estado: Estado) -> dict:
    texto, eventos = estado.get("resposta") or "", []
    # 0) chamadas de ferramenta "escritas" no texto (o modelo às vezes descreve em vez de chamar)
    texto = re.sub(r"\[?\b[a-z_]{4,40}\([^()]*=[^()]*\)\]?", "", texto).strip()
    # 0b) idioma: o modelo às vezes mistura chinês no português (ex.: "运费: R$ 19,90")
    if RX_CJK.search(texto):
        trechos = ", ".join(sorted(set(RX_CJK.findall(texto))))[:80]
        texto = _corrigir_idioma(texto)
        eventos.append(_evento(estado, "saida", "idioma", "corrigido", f"trechos em outro idioma: {trechos}", texto))
    # 0c) sacola: o modelo às vezes lista itens que não entraram (ou com o preço de outro produto de mesmo nome)
    if (estado.get("sacola") and "adicionar_a_sacola" in (estado.get("usadas") or [])
            and "sacola" not in (estado.get("trilha") or [])[-1:]):
        texto = _resumo_sacola(list(estado.get("sacola") or []), [], estado)
    # 0d) produto citado que NÃO existe no catálogo (o modelo às vezes inventa um nome parecido)
    from .catalogo import CATALOGO
    nomes_cat = {_nome_canonico(n) for n in CATALOGO.por_nome} if CATALOGO.por_nome else set()
    inventados = [n for n, _p in _citados_no_texto(texto) if " — " in _nome_canonico(n) and nomes_cat
                  and _nome_canonico(n) not in nomes_cat]
    if inventados:
        eventos.append(_evento(estado, "saida", "produto_inexistente", "sinalizado", ", ".join(inventados)[:200], texto))
        texto += ("\n\n_⚠️ Não encontrei no catálogo: " + ", ".join(f"**{n}**" for n in inventados)
                  + ". Peça para eu buscar um substituto._")
    # 1) vazamento do prompt do sistema
    n = _norm(texto)
    if any(f in n for f in TRECHOS_PROMPT):
        eventos.append(_evento(estado, "saida", "vazamento_prompt", "bloqueado", "resposta continha instruções internas", texto))
        texto = G.RESPOSTA_BLOQUEIO["jailbreak"]
    # 2) dados sensíveis na resposta (inclui o código interno do cliente, que não deve aparecer)
    texto = re.sub(r",?\s*\b(?:cliente\s+)?C\d{6}\b", "", texto)
    texto, achados = G.mascarar(texto)
    if achados:
        eventos.append(_evento(estado, "saida", "dados_sensiveis", "mascarado", ", ".join(achados), texto))
    # 2b) ação inventada: diz que colocou na sacola mas a ferramenta não rodou (nada foi para a sacola de verdade)
    if (RX_DIZ_QUE_ADICIONOU.search(texto) and "adicionar_a_sacola" not in (estado.get("usadas") or [])
            and not estado.get("sacola_atual")):   # sacola vazia de verdade: a afirmação é falsa
        eventos.append(_evento(estado, "saida", "acao_inventada", "corrigido", "disse que colocou na sacola sem a ferramenta", texto))
        texto += ("\n\n_⚠️ Correção: ainda não coloquei nada na sua sacola. Peça \"coloca o <produto> na sacola\" ou use o "
                  "botão **+ Sacola** do produto._")
    # 3) fundamentação: preço ou número de pedido sem nenhuma ferramenta consultada
    if not estado.get("usadas") and re.search(r"R\$\s?\d|\bP\d{7}\b", texto):
        eventos.append(_evento(estado, "saida", "sem_fundamentacao", "sinalizado", "valores citados sem consultar ferramentas", texto))
        texto += "\n\n_⚠️ Não confirmei esses valores no catálogo agora; confira na página do produto._"
    return {"resposta": texto, "eventos": eventos, "trilha": ["guardrail_saida"]}


# ───────────────────────────── trilha detalhada (o que cada nó decidiu) ─────────────────────────────
ROTULOS = {"dados_sensiveis": "dados sensíveis", "vazamento_prompt": "vazamento do prompt", "sem_fundamentacao": "sem fundamentação",
           "fora_do_escopo": "fora do escopo", "outro_cliente": "dados de outra conta",
           "unity_gateway": "service policy do Unity Gateway", "acao_inventada": "ação não executada",
           "idioma": "idioma corrigido", "produto_inexistente": "produto inexistente"}


def _detalhe(no: str, antes: Estado, out: dict) -> str:
    ev = out.get("eventos") or []
    if no == "memoria_carregar":
        i = out.get("memoria_info") or {}
        if i.get("status") != "ok":
            return ("Lakebase indisponível" if i.get("status") == "erro" else i.get("status", "")) + " · seguiu sem memória"
        if not i.get("mensagens"):
            return "nenhuma conversa anterior no Lakebase"
        return f"lembrou {i['mensagens']} mensagem(ns) de {i['conversas']} conversa(s) anterior(es) · Lakebase"
    if no == "memoria_gravar":
        i = out.get("memoria_info") or {}
        if i.get("gravado") and i.get("bloqueado"):
            return "turno bloqueado gravado para o admin (fora da memória do cliente)"
        if i.get("gravado"):
            return "turno gravado em loja.conversas (Lakebase)"
        if i.get("gravado") is False:
            return "falha ao gravar no Lakebase"
        return "nada a gravar (" + (i.get("status") or "sem cliente") + ")"
    if no == "guardrail_pii_entrada":
        return "mascarou " + ev[0]["detalhe"].replace("cartao", "cartão").upper() if ev else "nenhum dado sensível"
    if no == "guardrail_jailbreak":
        return out.get("motivo") if out.get("permitido") is False else "nenhuma regra violada"
    if no == "guardrail_juiz":
        if out.get("permitido") is False:
            return f"bloqueou: {ROTULOS.get(out.get('categoria'), out.get('categoria', ''))}" + (f" ({out['motivo']})" if out.get("motivo") else "")
        return f"ok · encaminhou para o {G.AGENTES.get(out.get('agente'), G.AGENTES['vendas'])['nome']}"
    if no == "bloqueio":
        return "resposta padrão de segurança"
    if no in G.AGENTES:
        if out.get("bloqueado"):
            return "bloqueado por uma service policy do Unity Gateway: " + ((out.get("eventos") or [{}])[0].get("detalhe") or "")
        modelo = ((out.get("modelos") or [""])[-1]).split(" (via")[0]
        if out.get("pendentes"):
            return "pediu " + ", ".join(c["nome"] for c in out["pendentes"]) + (f" · {modelo}" if modelo else "")
        return "redigiu a resposta" + (f" · {modelo}" if modelo else "")
    if no == "guardrail_ferramentas":
        pend = out.get("pendentes") or []
        neg = sum(1 for c in pend if c.get("negado"))
        cor = sum(1 for e in ev if e.get("acao") == "corrigido")
        partes = [f"{len(pend) - neg} liberada(s)"] + ([f"{neg} negada(s)"] if neg else []) + ([f"{cor} corrigida(s): cliente logado"] if cor else [])
        return ", ".join(partes)
    if no == "ferramentas":
        return "executou " + (", ".join(out.get("usadas") or []) or "nada (negadas)")
    if no == "guardrail_saida":
        return "; ".join(f"{e['acao']}: {ROTULOS.get(e['categoria'], e['categoria'])}" for e in ev) if ev else "resposta revisada: ok"
    return ""


def _status(no: str, out: dict) -> str:
    acoes = {e.get("acao") for e in out.get("eventos") or []}
    if no.startswith("memoria") and ((out.get("memoria_info") or {}).get("status") == "erro"
                                     or (out.get("memoria_info") or {}).get("gravado") is False):
        return "corrigido"   # Lakebase indisponível: o chat seguiu sem memória
    if no == "bloqueio" or out.get("permitido") is False or acoes & {"bloqueado", "negado"}:
        return "bloqueado"
    if acoes & {"mascarado", "corrigido", "sinalizado"}:
        return "corrigido"
    return "ok"


def _medido(no: str, fn):
    async def wrapper(estado: Estado, config: RunnableConfig) -> dict:
        t0 = time.perf_counter()
        args = (estado, config) if len(inspect.signature(fn).parameters) == 2 else (estado,)
        out = fn(*args)
        if inspect.isawaitable(out):
            out = await out
        out = dict(out or {})
        out["passos"] = [{"no": no, "status": _status(no, out), "detalhe": _detalhe(no, estado, out),
                          "ms": round((time.perf_counter() - t0) * 1000)}]
        return out
    wrapper.__name__ = no
    return wrapper


# ───────────────────────────── montagem do grafo ─────────────────────────────
def montar_grafo():
    g = StateGraph(Estado)
    g.add_node("memoria_carregar", _medido("memoria_carregar", memoria_carregar))
    g.add_node("memoria_gravar", _medido("memoria_gravar", memoria_gravar))
    g.add_node("guardrail_pii_entrada", _medido("guardrail_pii_entrada", guardrail_pii_entrada))
    g.add_node("guardrail_jailbreak", _medido("guardrail_jailbreak", guardrail_jailbreak))
    g.add_node("guardrail_juiz", _medido("guardrail_juiz", guardrail_juiz))
    g.add_node("bloqueio", _medido("bloqueio", bloqueio))
    for a in G.AGENTES:
        g.add_node(a, _medido(a, _no_agente(a)))
    g.add_node("guardrail_ferramentas", _medido("guardrail_ferramentas", guardrail_ferramentas))
    g.add_node("ferramentas", _medido("ferramentas", ferramentas))
    g.add_node("guardrail_saida", _medido("guardrail_saida", guardrail_saida))

    g.add_edge(START, "memoria_carregar")
    g.add_edge("memoria_carregar", "guardrail_pii_entrada")
    g.add_edge("guardrail_pii_entrada", "guardrail_jailbreak")
    g.add_conditional_edges("guardrail_jailbreak", rota_entrada, {"seguir": "guardrail_juiz", "bloqueio": "bloqueio"})
    g.add_conditional_edges("guardrail_juiz", rota_supervisor, {"bloqueio": "bloqueio", **{a: a for a in G.AGENTES}})
    for a in G.AGENTES:
        g.add_conditional_edges(a, rota_agente, {"guardrail_ferramentas": "guardrail_ferramentas", "guardrail_saida": "guardrail_saida"})
    g.add_edge("guardrail_ferramentas", "ferramentas")
    g.add_conditional_edges("ferramentas", rota_volta, {a: a for a in G.AGENTES})
    g.add_edge("guardrail_saida", "memoria_gravar")
    g.add_edge("memoria_gravar", END)
    g.add_edge("bloqueio", "memoria_gravar")   # o admin vê as perguntas bloqueadas também
    return g.compile()


TRECHOS_PROMPT = _trechos_do_prompt()
GRAFO = montar_grafo()


def mermaid() -> str:
    return GRAFO.get_graph().draw_mermaid()


ROTULOS_NOS = {"__start__": "▶ mensagem do cliente", "__end__": "✔ resposta",
               "memoria_carregar": "🧠 Memória: lembrar<br/><small>conversas anteriores · Lakebase</small>",
               "memoria_gravar": "🧠 Memória: gravar<br/><small>loja.conversas · Lakebase</small>",
               "guardrail_pii_entrada": "🛡️ Dados sensíveis<br/><small>mascara CPF, cartão, telefone</small>",
               "guardrail_jailbreak": "🛡️ Regras de segurança<br/><small>jailbreak · dados de outra conta</small>",
               "guardrail_juiz": "⚖️ Juiz + supervisor<br/><small>LLM classifica e escolhe o agente</small>",
               "bloqueio": "⛔ Bloqueio<br/><small>resposta padrão</small>",
               "vendas": "🛍️ Agente de Vendas", "pos_venda": "📦 Agente de Pós-venda", "analista": "📊 Agente Analista",
               "guardrail_ferramentas": "🛡️ Permissões das ferramentas<br/><small>só as do agente · cliente logado</small>",
               "ferramentas": "🔧 Ferramentas<br/><small>MCP da Loja · Genie MCP · Calendar MCP</small>",
               "guardrail_saida": "🛡️ Revisão da resposta<br/><small>PII · vazamento · fundamentação</small>"}


def mermaid_bonito() -> str:
    """Mermaid gerado a partir do PRÓPRIO grafo compilado (nós e arestas reais), com rótulos amigáveis."""
    g = GRAFO.get_graph()
    linhas = ["flowchart TD"]
    for no in g.nodes:
        rot = ROTULOS_NOS.get(no, no)
        forma = f'(["{rot}"])' if no.startswith("__") else f'["{rot}"]'
        linhas.append(f"  {no}{forma}")
    for e in g.edges:
        seta = "-.->" if e.conditional else "-->"
        linhas.append(f"  {e.source} {seta} {e.target}")
    linhas += ["  classDef guard fill:#FFF0EC,stroke:#FF3621,color:#0B2026",
               "  classDef agente fill:#EAF4FB,stroke:#2272B4,color:#0B2026",
               "  classDef fim fill:#0B2026,stroke:#0B2026,color:#fff",
               "  classDef memoria fill:#EEF7EE,stroke:#00A972,color:#0B2026",
               "  class memoria_carregar,memoria_gravar memoria",
               "  class guardrail_pii_entrada,guardrail_jailbreak,guardrail_juiz,guardrail_ferramentas,guardrail_saida,bloqueio guard",
               "  class vendas,pos_venda,analista,ferramentas agente", "  class __start__,__end__ fim"]
    return "\n".join(linhas)


def _ordenar_produtos(produtos: dict, resposta: str) -> list[dict]:
    """Cartões do chat. Se a resposta lista produtos (**nome**: R$ preço), os cartões são EXATAMENTE esses, na mesma
    ordem e pelo SKU certo (mesmo que tenham vindo da memória, sem busca nesta rodada). Senão, os das ferramentas."""
    citados = _citados_no_texto(resposta)
    if citados:
        out, vistos = [], set()
        for nome, preco in citados:
            p = _produto_citado(nome, preco, produtos)
            if p and p["produto_id"] not in vistos:
                vistos.add(p["produto_id"]); out.append(p)
        if out:
            return out
    txt = resposta.lower()
    citados = sorted((p for p in produtos.values() if (p.get("nome") or "").lower() in txt),
                     key=lambda p: txt.find(p["nome"].lower()))
    return citados + [p for p in produtos.values() if p not in citados]


async def executar(mensagens: list[dict], imagem: str | None, cliente_id: str | None, token_usuario: str | None = None,
                   conversa_id: str | None = None, sacola_atual: list[str] | None = None) -> dict:
    async with Client(mcp) as cliente:
        tools = ferramentas_openai((await cliente.list_tools()).tools) + FERRAMENTAS_LOCAIS
        final = await GRAFO.ainvoke(
            {"mensagens": mensagens, "imagem": imagem, "cliente_id": cliente_id, "conversa_id": conversa_id,
             "sacola_atual": sacola_atual,
             "eventos": [], "trilha": [], "passos": [], "usadas": []},
            config={"configurable": {"mcp": cliente, "ferramentas": tools, "token_usuario": token_usuario}, "recursion_limit": 40})
    agente = final.get("agente") if final.get("agente") in G.AGENTES else "vendas"
    return {"resposta": final.get("resposta") or "(sem resposta)", "ferramentas": final.get("usadas") or [],
            "produtos": _ordenar_produtos(final.get("produtos") or {}, final.get("resposta") or "")[:12], "laudo": final.get("laudo"),
            "genie": final.get("genie"), "modelos": final.get("modelos") or [], "bloqueado": bool(final.get("bloqueado")),
            "politica": final.get("politica"),
            "agente": {"id": agente, **G.AGENTES[agente]}, "guardrail": final.get("eventos") or [],
            "trilha": final.get("trilha") or [], "passos": final.get("passos") or [],
            "agenda": final.get("agenda"), "memoria": final.get("memoria_info") or {}, "sacola": final.get("sacola") or [],
            "acao": final.get("acao")}
