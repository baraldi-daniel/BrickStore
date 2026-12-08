"""
📅 Chegada do pedido na agenda do cliente.

1ª opção: cria o evento DE VERDADE no Google Calendar de quem está usando o App, pelo conector MCP gerenciado
         `system.ai.google_calendar` do Unity Gateway (ferramenta `calendar_event_create`). A chamada usa o token
         do PRÓPRIO usuário (autorização de usuário do Databricks Apps), então o evento cai na agenda dele.
Reserva: se o usuário não conectou o Google ou o App não tem o token dele, devolve um link "Adicionar ao Google
         Agenda" já preenchido e um arquivo .ics (funciona em qualquer calendário).
"""
import hashlib
import json
import logging
import os
import re
import urllib.parse
from datetime import date, datetime, timedelta

import httpx

from . import lakebase
from . import servicos as S

log = logging.getLogger("varejo")
CONECTOR = "system.ai.google_calendar"


def _dia_util(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def previsao_entrega(pedido_id: str, data_pedido, status: str | None = None) -> str | None:
    """Previsão determinística: 3 a 7 dias úteis após o pedido (o 'prazo da transportadora' do lab)."""
    if status in ("Cancelado", "Devolvido"):
        return None
    if isinstance(data_pedido, str):
        data_pedido = datetime.fromisoformat(data_pedido[:19].replace("T", " ")).date() if data_pedido else date.today()
    elif isinstance(data_pedido, datetime):
        data_pedido = data_pedido.date()
    dias = 3 + int(hashlib.md5(str(pedido_id).encode()).hexdigest(), 16) % 5
    prev = _dia_util(data_pedido or date.today(), dias)
    if status == "Em transporte" and prev <= date.today():   # ainda em trânsito: chega no próximo dia útil
        prev = _dia_util(date.today(), 1)
    return prev.isoformat()


def _pedido(pedido_id: str, cliente_id: str) -> dict | None:
    linhas = S.sql(f"""SELECT p.pedido_id, p.data_pedido, p.status, p.valor_total, i.produto_id, i.quantidade
                       FROM {lakebase.tabela('pedidos')} p JOIN {lakebase.tabela('itens_pedido')} i USING (pedido_id)
                       WHERE p.pedido_id = :p AND p.cliente_id = :c""", {"p": pedido_id, "c": cliente_id})
    if not linhas:
        return None
    from .catalogo import CATALOGO
    itens = []
    for l in linhas:
        prod = CATALOGO.produtos.get(l["produto_id"])
        itens.append(f"{int(l['quantidade'] or 1)}× {prod['nome'] if prod else l['produto_id']}")
    l0 = linhas[0]
    return {"pedido_id": pedido_id, "status": l0["status"], "valor_total": l0["valor_total"], "itens": itens,
            "previsao": previsao_entrega(pedido_id, l0["data_pedido"], l0["status"])}


def _evento(ped: dict) -> dict:
    dia = date.fromisoformat(ped["previsao"])
    titulo = f"Chega hoje: pedido {S.MARCA} {ped['pedido_id']}"
    descricao = (f"Previsão de entrega do seu pedido {ped['pedido_id']} na {S.MARCA}.\n\nItens:\n- " + "\n- ".join(ped["itens"][:10])
                 + f"\n\nValor: R$ {float(ped['valor_total'] or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                 + f"\nAcompanhe em https://{S.dominio()}/pedidos")
    return {"titulo": titulo, "descricao": descricao, "inicio": dia.isoformat(), "fim": (dia + timedelta(days=1)).isoformat()}


def link_google(ev: dict) -> str:
    datas = f"{ev['inicio'].replace('-', '')}/{ev['fim'].replace('-', '')}"
    return "https://calendar.google.com/calendar/render?" + urllib.parse.urlencode(
        {"action": "TEMPLATE", "text": ev["titulo"], "dates": datas, "details": ev["descricao"]})


def ics(ev: dict, uid: str) -> str:
    def esc(t):
        return t.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    agora = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:-//{S.MARCA}//Entrega//PT-BR", "BEGIN:VEVENT",
                        f"UID:{uid}@{S.dominio()}", f"DTSTAMP:{agora}", f"DTSTART;VALUE=DATE:{ev['inicio'].replace('-', '')}",
                        f"DTEND;VALUE=DATE:{ev['fim'].replace('-', '')}", f"SUMMARY:{esc(ev['titulo'])}",
                        f"DESCRIPTION:{esc(ev['descricao'])}", "BEGIN:VALARM", "TRIGGER:-PT12H", "ACTION:DISPLAY",
                        "DESCRIPTION:Seu pedido chega amanhã", "END:VALARM", "END:VEVENT", "END:VCALENDAR", ""])


class SemCriacao(RuntimeError):
    """O conector só expõe ferramentas de leitura (sem calendar_event_create)."""


def _escopos(token: str) -> str:
    """Só para diagnóstico: lê o claim 'scope' do JWT (o token em si nunca é registrado)."""
    try:
        import base64
        corpo = token.split(".")[1]
        corpo += "=" * (-len(corpo) % 4)
        return str(json.loads(base64.urlsafe_b64decode(corpo)).get("scope", "?"))
    except Exception:
        return "?"


FUSO = "America/Sao_Paulo"


def _resolver(p: dict, defs: dict) -> dict:
    """Desfaz $ref e anyOf/oneOf/allOf (campos opcionais vêm como anyOf: [{type: object}, {type: null}])."""
    for _ in range(5):
        if "$ref" in p:
            p = defs.get(p["$ref"].split("/")[-1], {})
            continue
        variantes = [v for k in ("anyOf", "oneOf", "allOf") for v in p.get(k) or [] if v.get("type") != "null"]
        if variantes and "type" not in p:
            p = next((v for v in variantes if v.get("type") == "object" or "properties" in v or "$ref" in v), variantes[0])
            continue
        break
    return p


def _formato_data(esquema: dict, chave_inicio: str | None) -> str:
    """'objeto' ({date: ...}, como na API do Google) ou 'texto' (RFC 3339). Na dúvida, objeto."""
    p = _resolver((esquema.get("properties") or {}).get(chave_inicio or "", {}), esquema.get("$defs") or esquema.get("definitions") or {})
    return "texto" if p.get("type") == "string" else "objeto"


def _argumentos(esquema: dict, ev: dict, formato: str | None = None) -> dict:
    """Argumentos do evento no formato do esquema da ferramenta (nomes e tipos variam entre versões do conector).
    'objeto' → evento de dia inteiro {date}; 'texto' → horário 09:00–10:00 (RFC 3339, fuso de Brasília)."""
    props = esquema.get("properties") or {}
    defs = esquema.get("$defs") or esquema.get("definitions") or {}
    obrig = set(esquema.get("required") or [])

    def chave(*opcoes):
        return next((k for k in props if k.lower().replace("_", "") in opcoes), None)

    ki, kf = chave("start", "starttime", "startdatetime", "startdate"), chave("end", "endtime", "enddatetime", "enddate")
    formato = formato or _formato_data(esquema, ki)

    def so_horario(k):                    # objeto que só aceita dateTime (sem "date")
        sub = _resolver(props.get(k) or {}, defs).get("properties") or {}
        return bool(sub) and "date" not in sub

    dia_inteiro = formato == "objeto" and not so_horario(ki or "start")

    def quando(k, dia, hora):
        hora_rfc = f"{dia}T{hora}:00-03:00"     # RFC 3339 completo, com segundos: 2026-12-08T09:00:00-03:00
        if formato == "texto":
            return hora_rfc
        if not dia_inteiro:
            return {"dateTime": hora_rfc, "timeZone": FUSO}
        return {"date": dia}

    args = {}
    k = chave("summary", "title", "name", "eventtitle");          args[k or "summary"] = ev["titulo"]
    k = chave("description", "details", "body", "notes")
    if k or not props: args[k or "description"] = ev["descricao"]
    args[ki or "start"] = quando(ki or "start", ev["inicio"], "09:00")
    # dia inteiro: fim = dia seguinte (exclusivo, como na API do Google); com horário: mesmo dia, 10:00
    args[kf or "end"] = quando(kf or "end", ev["fim"] if dia_inteiro else ev["inicio"], "10:00")
    k = chave("calendarid", "calendar")
    if k: args[k] = "primary"
    k = chave("timezone", "tz")
    if k and not dia_inteiro: args[k] = FUSO
    for k in obrig - set(args):   # obrigatório que não sabemos preencher: avisa no log
        log.warning("calendar: argumento obrigatório sem valor: %s", k)
    return args


async def _mcp_calendar(token: str, ev: dict) -> dict:
    """Chama calendar_event_create no MCP gerenciado do Google Calendar (Unity Gateway), como o usuário."""
    url = f"{S.ws().config.host.rstrip('/')}/ai-gateway/mcp-services/{CONECTOR}"
    cab = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def corpo(r: httpx.Response) -> dict:
        txt = r.text
        if "data:" in txt[:50]:
            txt = [l[5:] for l in txt.splitlines() if l.startswith("data:")][-1]
        return json.loads(txt)

    async with httpx.AsyncClient(timeout=40) as c:
        r = await c.post(url, headers=cab, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": S.MARCA.lower(), "version": "1"}}})
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code} · escopos do token: {_escopos(token)} · {r.text[:300]}")
        if r.headers.get("mcp-session-id"):
            cab["mcp-session-id"] = r.headers["mcp-session-id"]
        await c.post(url, headers=cab, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        # lê o esquema da ferramenta no próprio conector e monta os argumentos no formato que ela pede
        r = await c.post(url, headers=cab, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        r.raise_for_status()
        ferramentas = (corpo(r).get("result") or {}).get("tools") or []
        nomes = [f.get("name", "") for f in ferramentas]
        ferr = next((f for f in ferramentas if f.get("name") == "calendar_event_create"), None) or next(
            (f for f in ferramentas if "event" in f.get("name", "") and any(k in f["name"] for k in ("create", "insert", "add"))), None)
        log.info("calendar: ferramentas do conector: %s", ", ".join(nomes))
        if not ferr:
            raise SemCriacao(", ".join(nomes))
        esquema = ferr.get("inputSchema") or {}
        ki = next((k for k in (esquema.get("properties") or {}) if k.lower().replace("_", "") in
                   ("start", "starttime", "startdatetime", "startdate")), None)
        formato = _formato_data(esquema, ki)
        for i in range(2):
            args = _argumentos(esquema, ev, formato)
            r = await c.post(url, headers=cab, json={"jsonrpc": "2.0", "id": 3 + i, "method": "tools/call", "params": {
                "name": ferr["name"], "arguments": args}})
            r.raise_for_status()
            res = corpo(r)
            resultado = res.get("result") or {}
            texto = " ".join(x.get("text", "") for x in resultado.get("content") or [] if isinstance(x, dict))
            erro = (res["error"].get("message") or str(res["error"])) if "error" in res else (
                (texto or "erro no calendar_event_create") if resultado.get("isError") else None)
            if not erro:
                break
            log.warning("calendar: tentativa %s recusada (start=%s): %s", i + 1, args.get(ki or "start"), str(erro)[:300])
            if "400" not in erro and "badrequest" not in erro.lower().replace(" ", ""):
                break        # erro que não é de formato (login, permissão): não adianta tentar de novo
            formato = "texto" if formato == "objeto" else "objeto"   # Bad Request: tenta uma vez no outro formato de data
    if erro:
        raise RuntimeError(str(erro)[:300])
    try:
        dados = resultado.get("structuredContent") or json.loads(texto)
    except Exception:
        dados = {"resposta": texto[:300]}
    return dados


# 2ª opção: conexão HTTP do Unity Catalog com o login Google gerenciado pela Databricks (OAuth por usuário, escopo
# calendar.events). Serve quando o conector MCP do workspace só tem ferramentas de leitura (escrita ainda não liberada).
CONEXAO_GCAL = os.environ.get("NB_GCAL_CONEXAO", "")
PREFIXO_GCAL = os.environ.get("NB_GCAL_PREFIXO", "/calendar/v3")


class PrecisaLogin(RuntimeError):
    def __init__(self, msg: str, url: str | None):
        super().__init__(msg)
        self.url = url


def _url_login(txt: str) -> str | None:
    m = re.search(r"https://[^\s\"'<>]+", txt or "")
    return m.group(0).rstrip(".,)") if m else None


async def _conexao_calendar(token: str, ev: dict) -> dict:
    """Cria o evento de dia inteiro pela API do Google Calendar, pela conexão UC (como o usuário do App)."""
    host = S.ws().config.host.rstrip("/")
    evento = {"summary": ev["titulo"], "description": ev["descricao"], "start": {"date": ev["inicio"]},
              "end": {"date": ev["fim"]}, "reminders": {"useDefault": True}}
    caminho = f"{PREFIXO_GCAL.rstrip('/')}/calendars/primary/events"
    cab = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    erros = []
    async with httpx.AsyncClient(timeout=40) as c:
        tentativas = [   # 1º external-function (aceita o login do App, escopo model-serving); o proxy exige all-apis
            ("external-function", f"{host}/api/2.0/external-function",
             {"connection_name": CONEXAO_GCAL, "method": "POST", "path": caminho, "json": json.dumps(evento)}),
            ("proxy", f"{host}/api/2.0/unity-catalog/connections/{CONEXAO_GCAL}/proxy{caminho}", evento),
        ]
        for nome, url, corpo in tentativas:
            r = await c.post(url, headers=cab, json=corpo)
            txt = r.text
            baixo = txt.lower()
            # sem login do usuário na conexão: "Credential for user identity(...) is not found ... Please login first ... https://..."
            if "login first" in baixo or ("credential" in baixo and "not found" in baixo):
                raise PrecisaLogin(txt[:300], _url_login(txt.replace('\\"', '"')))
            if r.status_code < 300:
                try:
                    dados = r.json()
                except Exception:
                    dados = {"resposta": txt[:300]}
                if isinstance(dados, dict) and isinstance(dados.get("text"), str):   # external-function devolve o corpo como texto
                    try:
                        dados = json.loads(dados["text"])
                    except Exception:
                        pass
                if isinstance(dados, dict) and (dados.get("htmlLink") or dados.get("id")):
                    return dados
                if isinstance(dados, dict) and dados.get("error"):
                    erros.append(f"{nome}: {str(dados['error'])[:200]}")
                    continue
                erros.append(f"{nome}: resposta inesperada {str(dados)[:200]}")
                continue
            if any(k in baixo for k in ("login", "sign in", "authoriz", "consent", "not authenticated", "oauth")):
                url_login = _url_login(txt)
                if url_login or "credential" in baixo:
                    raise PrecisaLogin(txt[:300], url_login)
            erros.append(f"{nome}: HTTP {r.status_code} {txt[:200]}")
            log.warning("calendar via conexão %s (%s): HTTP %s %s", CONEXAO_GCAL, nome, r.status_code, txt[:400])
    raise RuntimeError(" | ".join(erros)[:400])


async def agendar_entrega(pedido_id: str, cliente_id: str | None, token_usuario: str | None) -> dict:
    if not cliente_id:
        return {"erro": "Nenhum cliente logado."}
    import asyncio
    ped = await asyncio.to_thread(_pedido, pedido_id, cliente_id)
    if not ped:
        return {"erro": f"Pedido {pedido_id} não encontrado para este cliente."}
    if not ped["previsao"]:
        return {"erro": f"O pedido {pedido_id} está {ped['status'].lower()} e não tem entrega prevista."}
    ev = _evento(ped)
    base = {"pedido_id": pedido_id, "previsao_entrega": ped["previsao"], "titulo": ev["titulo"],
            "link_google": link_google(ev), "ics_url": f"/api/agenda/entrega/{pedido_id}.ics?cliente_id={cliente_id}"}
    if not token_usuario:
        base["aviso"] = ("O App ainda não tem permissão para usar sua agenda (escopo «ai-gateway» na autorização de usuário). "
                         "Por enquanto, use o link abaixo.")
    else:
        try:
            dados = await _mcp_calendar(token_usuario, ev)
            link = dados.get("htmlLink") or dados.get("html_link") or (dados.get("event") or {}).get("htmlLink")
            return {**base, "criado": True, "via": f"MCP {CONECTOR}", "evento_link": link, "detalhe": dados}
        except SemCriacao as e:
            log.warning("Google Calendar via MCP: conector sem ferramenta de criar evento (ferramentas: %s)", e)
            if CONEXAO_GCAL:     # escrita do MCP não liberada neste workspace: cria pela conexão HTTP do Unity Catalog
                try:
                    dados = await _conexao_calendar(token_usuario, ev)
                    return {**base, "criado": True, "via": f"conexão {CONEXAO_GCAL}", "evento_link": dados.get("htmlLink"),
                            "detalhe": {k: dados.get(k) for k in ("id", "htmlLink", "summary", "start")}}
                except PrecisaLogin as pl:
                    base["aviso"] = ("Falta autorizar o App a criar eventos no seu Google Agenda (uma vez só). Clique em "
                                     "Conectar Google Agenda, faça o login e tente de novo. Por enquanto, use o link abaixo.")
                    base["login_conector"] = pl.url or f"{S.ws().config.host.rstrip('/')}/explore/connections/{CONEXAO_GCAL}"
                    base["erro_mcp"] = str(pl)[:200]
                    return {**base, "criado": False, "via": "link"}
                except Exception as e2:
                    log.warning("Google Calendar via conexão %s falhou: %s", CONEXAO_GCAL, str(e2)[:600])
                    base["aviso"] = f"Não consegui criar direto na sua agenda ({str(e2)[:160]}). Use o link abaixo."
                    base["erro_mcp"] = str(e2)[:300]
                    return {**base, "criado": False, "via": "link"}
            base["aviso"] = ("Neste workspace, o conector do Google Calendar só oferece ferramentas de leitura (não tem «criar "
                             "evento»). Use o botão Google Agenda abaixo: o evento já vem preenchido, é só salvar.")
            base["erro_mcp"] = f"ferramentas do conector: {e}"[:400]
        except Exception as e:
            log.warning("Google Calendar via MCP falhou: %s", str(e)[:600])
            if CONEXAO_GCAL:     # o conector falhou (formato, login, permissão): tenta pela conexão HTTP do Unity Catalog
                try:
                    dados = await _conexao_calendar(token_usuario, ev)
                    return {**base, "criado": True, "via": f"conexão {CONEXAO_GCAL}", "evento_link": dados.get("htmlLink"),
                            "detalhe": {k: dados.get(k) for k in ("id", "htmlLink", "summary", "start")}}
                except PrecisaLogin as pl:
                    base["login_conector"] = pl.url
                except Exception as e2:
                    log.warning("Google Calendar via conexão %s também falhou: %s", CONEXAO_GCAL, str(e2)[:400])
            msg = str(e)
            if ("403" in msg or "401" in msg) and "ai-gateway" not in _escopos(token_usuario):
                base["aviso"] = ("Seu login no App ainda não tem a permissão «ai-gateway». Se o admin já adicionou o escopo "
                                 "(Compute → Apps → Edit → User authorization), abra o App numa janela anônima (ou apague os "
                                 "cookies do App) e aceite o consentimento. Por enquanto, use o link abaixo.")
            elif "403" in msg or "401" in msg:
                base["aviso"] = ("Sem acesso ao Google Calendar: conecte sua conta em AI Gateway → MCP → Google Calendar → Connect. "
                                 "Por enquanto, use o link abaixo.")
            elif any(t in msg.lower() for t in ("auth", "login", "credential", "connect", "oauth")):
                base["aviso"] = ("Conecte seu Google Calendar: AI Gateway → MCP → Google Calendar → Connect. "
                                 "Por enquanto, use o link abaixo.")
            else:
                base["aviso"] = f"Não consegui criar direto na sua agenda ({msg[:160]}). Use o link abaixo."
            base["erro_mcp"] = str(e)[:200]
    return {**base, "criado": False, "via": "link"}


def ics_do_pedido(pedido_id: str, cliente_id: str) -> str | None:
    ped = _pedido(pedido_id, cliente_id)
    if not ped or not ped["previsao"]:
        return None
    return ics(_evento(ped), pedido_id)
