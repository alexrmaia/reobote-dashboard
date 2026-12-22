import streamlit as st
import requests
import pandas as pd
import altair as alt
from datetime import datetime, timedelta, date
import urllib.parse
from supabase import create_client, Client
from st_click_detector import click_detector
import hashlib
import hmac
import re
from html import unescape
import time
from typing import Any, Callable, Iterable

# =========================
# CONFIG
# =========================
st.set_page_config(page_title="Reobote Imports", page_icon="🛒", layout="wide", initial_sidebar_state="expanded")

CLIENT_ID     = st.secrets["ML_CLIENT_ID"]
CLIENT_SECRET = st.secrets["ML_CLIENT_SECRET"]
REDIRECT_URI  = st.secrets["ML_REDIRECT_URI"]
SUPABASE_URL  = st.secrets["SUPABASE_URL"]
SUPABASE_KEY  = st.secrets["SUPABASE_KEY"]

ML_AUTH_URL  = "https://auth.mercadolivre.com.br/authorization"
ML_TOKEN_URL = "https://api.mercadolibre.com/oauth/token"
ML_API_BASE  = "https://api.mercadolibre.com"

@st.cache_resource
def get_supabase() -> Client:
    return create_client(SUPABASE_URL, SUPABASE_KEY)

# =========================
# SUPABASE HELPERS
# =========================
def load_custos(user_id):
    sb = get_supabase()
    resp = sb.table("custos_sku").select("*").eq("user_id", user_id).execute()
    if not resp.data:
        return pd.DataFrame(columns=["id","sku","produto","vigencia","qtd_comprada","qtd_disponivel",
                                     "custo_produto","frete_fornecedor","embalagem","outros_custos","margem_alvo","observacao"])
    df = pd.DataFrame(resp.data)
    df["vigencia"] = pd.to_datetime(df["vigencia"], errors="coerce")
    return df.sort_values("vigencia", na_position="first").reset_index(drop=True)

def save_custo(user_id, row):
    sb = get_supabase()
    row["user_id"] = user_id
    row["updated_at"] = datetime.now().isoformat()
    if row.get("id"):
        sb.table("custos_sku").update(row).eq("id", row["id"]).execute()
    else:
        sb.table("custos_sku").insert(row).execute()

def save_custos_batch(user_id, df):
    sb = get_supabase()
    records = []
    for _, row in df.iterrows():
        rec = {
            "user_id": user_id,
            "sku": str(row.get("sku","")),
            "produto": str(row.get("produto","")),
            "vigencia": row["vigencia"].strftime("%Y-%m-%d") if pd.notna(row.get("vigencia")) else None,
            "qtd_comprada": int(row.get("qtd_comprada", 0) or 0),
            "qtd_disponivel": float(row.get("qtd_disponivel", 0) or 0),
            "custo_produto": float(row.get("custo_produto", 0) or 0),
            "frete_fornecedor": float(row.get("frete_fornecedor", 0) or 0),
            "embalagem": float(row.get("embalagem", 0) or 0),
            "outros_custos": float(row.get("outros_custos", 0) or 0),
            "margem_alvo": float(row.get("margem_alvo", 0) or 0),
            "observacao": str(row.get("observacao","") or ""),
            "updated_at": datetime.now().isoformat(),
        }
        if row.get("id"):
            rec["id"] = int(row["id"])
        records.append(rec)
    if records:
        sb.table("custos_sku").upsert(records, on_conflict="id").execute()

def load_regime(user_id):
    sb = get_supabase()
    resp = sb.table("regime_tributario").select("*").eq("user_id", user_id).order("vigencia").execute()
    if not resp.data:
        return pd.DataFrame(columns=["id","vigencia","regime","aliquota"])
    df = pd.DataFrame(resp.data)
    df["vigencia"] = pd.to_datetime(df["vigencia"], errors="coerce")
    return df

def save_regime(user_id, row):
    sb = get_supabase()
    row["user_id"] = user_id
    if row.get("id"):
        sb.table("regime_tributario").update(row).eq("id", row["id"]).execute()
    else:
        sb.table("regime_tributario").insert(row).execute()

def load_fifo_consumo(user_id):
    sb = get_supabase()
    out = {}
    offset, page = 0, 1000
    while True:
        resp = sb.table("fifo_consumo").select("*").eq("user_id", user_id).range(offset, offset + page - 1).execute()
        rows = resp.data or []
        for r in rows:
            out[r["venda_id"]] = r
        if len(rows) < page:
            break
        offset += page
    return out

def load_correcoes(user_id):
    sb = get_supabase()
    resp = sb.table("correcoes_custo").select("*").eq("user_id", user_id).execute()
    return {r["venda_id"]: r for r in (resp.data or [])}

def save_correcao(user_id, venda_id, custo, motivo=""):
    sb = get_supabase()
    sb.table("correcoes_custo").upsert({
        "user_id": user_id,
        "venda_id": str(venda_id),
        "custo_unitario": float(custo),
        "motivo": motivo,
    }, on_conflict="user_id,venda_id").execute()

def delete_correcao(user_id, venda_id):
    sb = get_supabase()
    sb.table("correcoes_custo").delete().eq("user_id", user_id).eq("venda_id", str(venda_id)).execute()

def load_capital(user_id):
    sb = get_supabase()
    resp = sb.table("capital_investido").select("*").eq("user_id", user_id).order("data").execute()
    if not resp.data:
        return pd.DataFrame(columns=["id","data","valor","descricao","categoria"])
    df = pd.DataFrame(resp.data)
    df["data"] = pd.to_datetime(df["data"], errors="coerce")
    df["valor"] = pd.to_numeric(df["valor"], errors="coerce")
    return df

def save_capital(user_id, row):
    sb = get_supabase()
    row["user_id"] = user_id
    if row.get("id"):
        sb.table("capital_investido").update(row).eq("id", row["id"]).execute()
    else:
        sb.table("capital_investido").insert(row).execute()

# --- Snapshots dos sensores ocultos da conta ML (para detectar mudanças) ---
# Tabela sugerida no Supabase: sensores_conta
#   colunas: user_id (text), data (date), snapshot (jsonb)
#   chave única: (user_id, data)  -> 1 snapshot por dia
def load_sensores_hist(user_id, limite=60):
    sb = get_supabase()
    resp = (sb.table("sensores_conta").select("*")
            .eq("user_id", user_id).order("data", desc=True).limit(limite).execute())
    if not resp.data:
        return pd.DataFrame(columns=["data", "snapshot"])
    df = pd.DataFrame(resp.data)
    df["data"] = pd.to_datetime(df["data"], errors="coerce")
    return df.sort_values("data")

def salvar_snapshot_sensores(user_id, snapshot):
    """Grava (ou atualiza) o snapshot de HOJE. Idempotente: upsert por (user_id, data)."""
    from datetime import date as _date
    import json as _json
    sb = get_supabase()
    hoje = _date.today().strftime("%Y-%m-%d")
    try:
        sb.table("sensores_conta").upsert(
            {"user_id": user_id, "data": hoje, "snapshot": _json.dumps(snapshot, ensure_ascii=False)},
            on_conflict="user_id,data").execute()
    except Exception:
        pass

def detectar_mudancas_sensores(hist_df, snapshot_atual):
    """
    Compara o snapshot atual com o último snapshot DIFERENTE de hoje.
    Retorna dict {campo: {"de": x, "para": y, "quando": data}} só dos que mudaram.
    """
    import json as _json
    if hist_df is None or hist_df.empty:
        return {}
    from datetime import date as _date
    hoje = pd.Timestamp(_date.today())
    anteriores = hist_df[hist_df["data"] < hoje]
    if anteriores.empty:
        return {}
    ultimo = anteriores.iloc[-1]
    try:
        prev = _json.loads(ultimo["snapshot"]) if isinstance(ultimo["snapshot"], str) else ultimo["snapshot"]
    except Exception:
        return {}
    mudancas = {}
    for k, v_atual in snapshot_atual.items():
        v_ant = prev.get(k)
        if v_ant != v_atual:
            mudancas[k] = {"de": v_ant, "para": v_atual,
                           "quando": ultimo["data"].strftime("%d/%m")}
    return mudancas

# =========================
# OAUTH
# =========================
def get_auth_url():
    params = {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI}
    return f"{ML_AUTH_URL}?{urllib.parse.urlencode(params)}"

def exchange_code_for_token(code):
    resp = requests.post(ML_TOKEN_URL, data={
        "grant_type": "authorization_code", "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET, "code": code, "redirect_uri": REDIRECT_URI,
    }, headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    return resp.json()

def refresh_access_token(refresh_token):
    resp = requests.post(ML_TOKEN_URL, data={
        "grant_type": "refresh_token", "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET, "refresh_token": refresh_token,
    }, headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    return resp.json()

def get_token():
    if "access_token" not in st.session_state:
        return None
    if datetime.now().timestamp() >= st.session_state.get("expires_at", 0) - 60:
        data = refresh_access_token(st.session_state.get("refresh_token", ""))
        if "access_token" not in data:
            return None
        save_token(data)
    return st.session_state["access_token"]

def save_token(data):
    st.session_state["access_token"]  = data["access_token"]
    st.session_state["refresh_token"] = data.get("refresh_token", "")
    st.session_state["user_id"]       = data.get("user_id", "")
    st.session_state["expires_at"]    = datetime.now().timestamp() + data.get("expires_in", 21600)

# =========================
# API
# =========================
@st.cache_data(ttl=300, show_spinner=False)
def get_user_info(user_id, token):
    headers = {"Authorization": f"Bearer {token}"}
    # 1) tenta pelo id informado, se houver
    if user_id:
        try:
            resp = requests.get(f"{ML_API_BASE}/users/{user_id}", headers=headers, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
    # 2) fallback: /users/me retorna a conta dona do token (não depende do user_id da sessão)
    try:
        resp = requests.get(f"{ML_API_BASE}/users/me", headers=headers, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return {}

def extrair_marcadores_conta(info):
    """
    Extrai da resposta de /users/{id} os marcadores internos de classificação
    da conta no ML. Retorna dict pronto para exibir como tags.
    Campos podem vir ausentes dependendo do tipo/país da conta.
    """
    rep = info.get("seller_reputation", {}) or {}
    metrics = rep.get("metrics", {}) or {}
    credit = info.get("credit", {}) or {}
    return {
        "seller_experience": info.get("seller_experience"),      # ex.: NEWBIE, INTERMEDIATE, ADVANCED
        "level_id":          rep.get("level_id"),                # ex.: 5_green, None (=conta nova)
        "power_seller_status": rep.get("power_seller_status"),   # Silver/Gold/Platinum (MercadoLíder)
        "points":            info.get("points"),                 # placar interno
        "user_type":         info.get("user_type"),              # normal, brand, etc.
        "tags":              info.get("tags", []) or [],         # brand_new, mshops, normal...
        "site_status":       (info.get("status", {}) or {}).get("site_status"),
        "credit_rank":       credit.get("rank"),                 # newbie... (motor de crédito)
        "credit_level_id":   credit.get("credit_level_id"),      # ex.: MLB5
        "transactions_total": (rep.get("transactions", {}) or {}).get("total"),
        "claims_rate":       (metrics.get("claims", {}) or {}).get("rate"),
        "delayed_rate":      (metrics.get("delayed_handling_time", {}) or {}).get("rate"),
        "cancel_rate":       (metrics.get("cancellations", {}) or {}).get("rate"),
    }

def montar_snapshot_sensores(mk):
    """Só os sensores que valem vigiar ao longo do tempo (invisíveis na plataforma)."""
    return {
        "seller_experience": mk.get("seller_experience"),
        "credit_rank":       mk.get("credit_rank"),
        "credit_level_id":   mk.get("credit_level_id"),
        "claims_rate":       mk.get("claims_rate"),
        "delayed_rate":      mk.get("delayed_rate"),
        "cancel_rate":       mk.get("cancel_rate"),
    }

def _mapa_cor(level_id):
    """Traduz o level_id do ML (ex.: 5_green) para o rótulo do velocímetro de cor."""
    m = {
        "1_red": "1 Red", "2_orange": "2 Orange", "3_yellow": "3 Yellow",
        "4_light_green": "4 L.Green", "5_green": "5 Green",
    }
    return m.get(str(level_id), "—")

def _svg_estagios(titulo, estagios, atual, mudou=False):
    """Velocímetro de estágios (régua ordinal): trilha com paradas, a atual destacada."""
    n = len(estagios)
    try:
        idx = [e.upper() for e in estagios].index(str(atual).upper()) if atual else -1
    except ValueError:
        idx = -1
    W, H, pad = 300, 74, 16
    step = (W - 2 * pad) / max(n - 1, 1)
    dots = ""
    for i, nome in enumerate(estagios):
        cx = pad + i * step
        ativo = (i == idx)
        cor = "#7C3AED" if ativo else "#D9D5E8"
        r = 11 if ativo else 7
        dots += f'<circle cx="{cx:.0f}" cy="30" r="{r}" fill="{cor}"/>'
        peso = "800" if ativo else "500"
        corT = "#4C1D95" if ativo else "#9CA3AF"
        dots += (f'<text x="{cx:.0f}" y="62" text-anchor="middle" '
                 f'font-size="10" font-weight="{peso}" fill="{corT}">{nome}</text>')
    linha = f'<line x1="{pad}" y1="30" x2="{W-pad}" y2="30" stroke="#E5E1F0" stroke-width="3"/>'
    if idx > 0:
        xfim = pad + idx * step
        linha += f'<line x1="{pad}" y1="30" x2="{xfim:.0f}" y2="30" stroke="#7C3AED" stroke-width="3"/>'
    seta = ""
    if mudou:
        seta = f'<text x="{W-pad}" y="14" text-anchor="end" font-size="11" fill="#D97706" font-weight="800">▲ mudou</text>'
    return (f'<div style="background:#fff;border:1px solid #EEE;border-radius:14px;padding:10px 6px 4px;">'
            f'<div style="font-size:11px;font-weight:800;color:#6B7280;padding-left:12px;">{titulo}</div>'
            f'<svg viewBox="0 0 {W} {H}" width="100%" height="{H}">{linha}{dots}{seta}</svg></div>')

def _svg_gauge_meta(titulo, valor_rate, teto_verde, teto_amarelo):
    """
    Barra com zona verde/amarela/vermelha e ponteiro. valor_rate e tetos em fração (0-1).
    Mostra o fôlego: quanto você usa do limite antes de cair de faixa.
    """
    try:
        v = float(valor_rate or 0)
    except Exception:
        v = 0.0
    escala = max(teto_amarelo * 1.4, v * 1.2, 0.0001)
    W, H = 300, 58
    pad = 12
    largura = W - 2 * pad
    def x(frac): return pad + min(frac / escala, 1.0) * largura
    xv = x(teto_verde); xa = x(teto_amarelo); xp = x(v)
    barra = (f'<rect x="{pad}" y="20" width="{largura}" height="12" rx="6" fill="#FEE2E2"/>'
             f'<rect x="{pad}" y="20" width="{xa-pad:.0f}" height="12" rx="6" fill="#FEF3C7"/>'
             f'<rect x="{pad}" y="20" width="{xv-pad:.0f}" height="12" rx="6" fill="#DCFCE7"/>')
    ponteiro = (f'<line x1="{xp:.0f}" y1="14" x2="{xp:.0f}" y2="38" stroke="#111827" stroke-width="2.5"/>'
                f'<circle cx="{xp:.0f}" cy="14" r="3.5" fill="#111827"/>')
    pct = f"{v*100:.2f}%"
    dentro_verde = v <= teto_verde
    cor_val = "#16A34A" if dentro_verde else ("#D97706" if v <= teto_amarelo else "#DC2626")
    return (f'<div style="background:#fff;border:1px solid #EEE;border-radius:14px;padding:10px 6px 6px;">'
            f'<div style="display:flex;justify-content:space-between;padding:0 12px;">'
            f'<span style="font-size:11px;font-weight:800;color:#6B7280;">{titulo}</span>'
            f'<span style="font-size:13px;font-weight:900;color:{cor_val};">{pct}</span></div>'
            f'<svg viewBox="0 0 {W} {H}" width="100%" height="{H}">{barra}{ponteiro}</svg></div>')

@st.cache_data(ttl=300, show_spinner=False)
def get_saude_anuncios(user_id, token):
    """
    Conta anúncios por estado de saúde (reputation_health_gauge), MAS cruzando
    com status=active — porque um anúncio pausado aparece como 'perdendo exposição'
    por definição (não é problema, é intencional). Só interessa o que está ATIVO
    E perdendo exposição ao mesmo tempo. Rápido: usa paging.total.
    """
    headers = {"Authorization": f"Bearer {token}"}
    resultado = {"healthy": None, "warning": None, "unhealthy": None,
                 "ids_unhealthy": [], "ids_warning": [], "erro": None,
                 "unhealthy_ativos": None, "warning_ativos": None,
                 "ids_unhealthy_ativos": [], "ids_warning_ativos": []}
    for gauge in ("healthy", "warning", "unhealthy"):
        try:
            # total geral do gauge (inclui pausados)
            r = requests.get(f"{ML_API_BASE}/users/{user_id}/items/search",
                             headers=headers,
                             params={"reputation_health_gauge": gauge, "limit": 50, "offset": 0},
                             timeout=20)
            if r.status_code != 200:
                resultado["erro"] = f"HTTP {r.status_code} em {gauge}"
                continue
            data = r.json()
            resultado[gauge] = data.get("paging", {}).get("total", 0)
            if gauge in ("unhealthy", "warning"):
                resultado[f"ids_{gauge}"] = data.get("results", [])[:50]
                # agora só os ATIVOS desse gauge (o que realmente importa)
                ra = requests.get(f"{ML_API_BASE}/users/{user_id}/items/search",
                                  headers=headers,
                                  params={"reputation_health_gauge": gauge,
                                          "status": "active", "limit": 50, "offset": 0},
                                  timeout=20)
                if ra.status_code == 200:
                    da = ra.json()
                    resultado[f"{gauge}_ativos"] = da.get("paging", {}).get("total", 0)
                    resultado[f"ids_{gauge}_ativos"] = da.get("results", [])[:50]
        except Exception as e:
            resultado["erro"] = str(e)
    return resultado

@st.cache_data(ttl=300, show_spinner=False)
def get_item_cru(item_id, token):
    """Lê o /items/{id} (recurso que existe) e devolve os campos de qualidade/estado."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r = requests.get(f"{ML_API_BASE}/items/{item_id}",
                         headers=headers,
                         params={"include_attributes": "all"}, timeout=15)
        if r.status_code != 200:
            return {"item_id": item_id, "erro": f"HTTP {r.status_code}"}
        d = r.json()
        return {
            "item_id": item_id,
            "title": d.get("title"),
            "status": d.get("status"),
            "sub_status": d.get("sub_status"),
            "tags": d.get("tags"),
            "health": d.get("health"),
            "catalog_listing": d.get("catalog_listing"),
            "erro": None,
        }
    except Exception as e:
        return {"item_id": item_id, "erro": str(e)}

@st.cache_data(ttl=300, show_spinner=False)
def get_itens_por_filtro_qualidade(user_id, token):
    """
    Usa filtros da busca de itens (que funcionam nesta conta) para achar causas
    de perda de exposição, sem depender de endpoints /health por item.
    """
    headers = {"Authorization": f"Bearer {token}"}
    achados = {}
    filtros = {
        "incomplete_technical_specs": {"tags": "incomplete_technical_specs"},
        "missing_product_identifiers": {"missing_product_identifiers": "true"},
    }
    for nome, params in filtros.items():
        try:
            p = {**params, "limit": 50}
            r = requests.get(f"{ML_API_BASE}/users/{user_id}/items/search",
                             headers=headers, params=p, timeout=20)
            if r.status_code == 200:
                data = r.json()
                achados[nome] = {"total": data.get("paging", {}).get("total", 0),
                                 "ids": data.get("results", [])[:50]}
            else:
                achados[nome] = {"erro": f"HTTP {r.status_code}"}
        except Exception as e:
            achados[nome] = {"erro": str(e)}
    return achados

@st.cache_data(ttl=300, show_spinner=False)
def get_orders(user_id, token, date_from, date_to):
    headers = {"Authorization": f"Bearer {token}"}
    orders, offset, limit = [], 0, 50
    while True:
        resp = requests.get(f"{ML_API_BASE}/orders/search", headers=headers, params={
            "seller": user_id, "order.date_created.from": date_from,
            "order.date_created.to": date_to, "sort": "date_desc",
            "offset": offset, "limit": limit,
        }, timeout=30)
        if resp.status_code != 200:
            break
        data = resp.json()
        results = data.get("results", [])
        orders.extend(results)
        paging = data.get("paging", {})
        offset += limit
        if offset >= paging.get("total", 0) or not results:
            break
    return orders

def get_orders_reembolsados(orders):
    """
    Identifica orders com reembolso verificando payments[].transaction_amount_refunded > 0.
    Usa a lista de orders já buscada — sem chamadas extras à API.
    Retorna dict {order_id: valor_reembolsado}.
    """
    reembolsadas = {}
    for order in orders:
        order_id    = str(order.get("id", ""))
        reembolsado = 0.0
        for payment in order.get("payments", []):
            refunded = float(payment.get("transaction_amount_refunded") or 0)
            reembolsado += refunded
        if reembolsado > 0:
            reembolsadas[order_id] = reembolsado
    return reembolsadas

@st.cache_data(ttl=1800, show_spinner=False)
def get_claims_por_pedidos(order_ids_tuple, token_hash, token):
    """
    Busca as reclamações (claims) de uma lista de pedidos — uma chamada por pedido,
    em paralelo (mesmo padrão de fetch_shipments_batch: ThreadPoolExecutor).

    Por quê pedido a pedido em vez de um filtro único por vendedor+período?
    Testamos /post-purchase/v1/claims/search com players.role + players.user_id +
    date_created.from/.to (parâmetros documentados em espelhos regionais do dev center)
    e a API devolveu "atLeastOneFilterProvided" — ou seja, nenhum desses nomes foi
    reconhecido como filtro válido. O par resource=order + resource_id={pedido} é a
    combinação mais consistente entre as fontes oficiais, e como já temos a lista de
    pedidos do período (via /orders/search), não precisamos de um filtro por data aqui.

    Cache de 30 min (em vez de 5) porque reclamação é evento raro e isso corta bastante
    o volume de chamadas repetidas — o principal motivo de bater rate limit (429) era
    refazer todas essas centenas de chamadas a cada 5 min de recarregamento da página.

    Rate limit (429): tenta de novo até 3x por pedido, com espera progressiva
    (respeitando o header Retry-After da API quando ele vem, senão 1s/2s/4s), e reduz
    a concorrência pra não estourar de novo.

    Retorna: (dict {order_id: [claims]}, erro_amostra, n_falhas) — erro_amostra é o
    texto bruto de uma falha (a última encontrada) pra debug, e n_falhas é a contagem
    exata de pedidos que não puderam ser verificados, mesmo depois das tentativas.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if not order_ids_tuple:
        return {}, None, 0
    headers = {"Authorization": f"Bearer {token}"}

    def fetch_one(oid):
        ultimo_erro = None
        for tentativa in range(3):
            try:
                resp = requests.get(f"{ML_API_BASE}/post-purchase/v1/claims/search", headers=headers, params={
                    "resource": "order", "resource_id": oid, "limit": 50, "offset": 0,
                }, timeout=15)
            except Exception as e:
                ultimo_erro = f"Falha de conexão (pedido {oid}): {e}"
                time.sleep(2 ** tentativa)
                continue
            if resp.status_code == 429:
                ultimo_erro = f"HTTP 429 (pedido {oid}): rate limit"
                espera = float(resp.headers.get("Retry-After", 2 ** tentativa))
                time.sleep(espera)
                continue
            if resp.status_code != 200:
                return oid, [], f"HTTP {resp.status_code} (pedido {oid}): {resp.text[:300]}"
            data    = resp.json()
            results = data.get("data") or data.get("results") or []
            return oid, results, None
        return oid, [], ultimo_erro

    out, erro_amostra, n_falhas = {}, None, 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for future in as_completed({ex.submit(fetch_one, oid): oid for oid in order_ids_tuple}):
            oid, results, erro = future.result()
            if erro:
                n_falhas += 1
                erro_amostra = erro
            elif results:
                out[oid] = results
    return out, erro_amostra, n_falhas

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_fretes_batch(shipping_ids_tuple, token_hash, token):
    """
    Retorna dict {shipping_id: custo_frete (float)}.
    Mantido para compatibilidade — usa internamente fetch_shipments_batch.
    """
    full = fetch_shipments_batch(shipping_ids_tuple, token_hash, token)
    return {sid: info.get("cost", 0.0) for sid, info in full.items()}


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_shipments_batch(shipping_ids_tuple, token_hash, token):
    """
    Busca shipments em paralelo. Retorna dict {sid: {"cost": float, "status": str, "reverse_fee": float}}.
    Uma única função para evitar chamar /shipments/{id} duas vezes.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if not shipping_ids_tuple:
        return {}
    headers = {"Authorization": f"Bearer {token}"}
    def fetch_one(sid):
        try:
            resp = requests.get(f"{ML_API_BASE}/shipments/{sid}", headers=headers, timeout=15)
            if resp.status_code != 200:
                return sid, {"cost": 0.0, "status": "", "reverse_fee": 0.0}
            data = resp.json()
            opt  = data.get("shipping_option", {}) or {}
            lc   = float(opt.get("list_cost") or 0)
            ec   = float(opt.get("cost") or 0)
            cost = max(lc - ec, 0)
            status = (data.get("status") or "").lower()
            ret    = data.get("return_details", {}) or {}
            rev_fee = float(ret.get("reverse_shipping_fee") or 0)
            return sid, {"cost": cost, "status": status, "reverse_fee": rev_fee}
        except:
            return sid, {"cost": 0.0, "status": "", "reverse_fee": 0.0}
    out = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for future in as_completed({ex.submit(fetch_one, sid): sid for sid in shipping_ids_tuple}):
            sid, info = future.result()
            out[sid] = info
    return out


@st.cache_data(ttl=86400, show_spinner=False)
def get_advertiser_id(token_hash, token):
    """Descobre o advertiser_id vinculado ao token. Cache de 24h (raramente muda)."""
    try:
        resp = requests.get(
            f"{ML_API_BASE}/advertising/advertisers",
            headers={"Authorization": f"Bearer {token}", "api-version": "1"},
            params={"product_id": "PADS"},
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        advs = data.get("advertisers") or data.get("results") or []
        if advs and isinstance(advs, list):
            return advs[0].get("advertiser_id") or advs[0].get("id")
    except Exception:
        pass
    return None


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_ads_cost(advertiser_id, token_hash, token, date_from_ymd, date_to_ymd):
    """
    Busca o gasto total em Product Ads no período.
    date_from_ymd / date_to_ymd no formato 'YYYY-MM-DD'.
    Range máximo da API: 90 dias.
    Retorna float (R$).
    
    NOTA: endpoint legado foi depreciado em 27/mai/2026. Novo path:
    /marketplace/advertising/{SITE_ID}/advertisers/{advertiser_id}/product_ads/campaigns/search
    """
    if not advertiser_id:
        return 0.0
    _SITE_ID = "MLB"  # Brasil
    try:
        resp = requests.get(
            f"{ML_API_BASE}/marketplace/advertising/{_SITE_ID}/advertisers/{advertiser_id}/product_ads/campaigns/search",
            headers={"Authorization": f"Bearer {token}", "api-version": "2"},
            params={
                "date_from": date_from_ymd,
                "date_to": date_to_ymd,
                "metrics": "cost",
                "metrics_summary": "true",
                "limit": 50,
                "offset": 0,
            },
            timeout=20,
        )
        if resp.status_code != 200:
            return 0.0
        data = resp.json()
        results = data.get("results", []) or []
        if results:
            return float(sum((c.get("metrics", {}) or {}).get("cost", 0) or 0 for c in results))
        summary = data.get("metrics_summary") or {}
        return float(summary.get("cost") or 0)
    except Exception:
        return 0.0


@st.cache_data(ttl=1800, show_spinner=False)
def get_recebimentos_futuros(user_id, token_hash, token):
    """
    Busca orders aprovadas dos últimos 90 dias, coleta os payment IDs,
    e chama /collections/{id} em paralelo pra pegar money_release_date + net_received_amount.
    Retorna DataFrame com colunas: data (date), valor (float).
    Só datas >= hoje (ou seja, dinheiro AINDA A LIBERAR).
    """
    from datetime import datetime, date, timedelta
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import zoneinfo
    _tz = zoneinfo.ZoneInfo("America/Sao_Paulo")
    _hoje = datetime.now(_tz).date()
    _from = (_hoje - timedelta(days=90)).strftime("%Y-%m-%dT00:00:00.000-03:00")
    _to   = (_hoje + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000-03:00")

    headers = {"Authorization": f"Bearer {token}"}

    # 1) Buscar orders + coletar payment IDs
    payment_ids = []
    offset, limit = 0, 50
    while True:
        try:
            r = requests.get(f"{ML_API_BASE}/orders/search",
                headers=headers,
                params={"seller": user_id,
                        "order.date_created.from": _from,
                        "order.date_created.to": _to,
                        "sort": "date_desc",
                        "offset": offset, "limit": limit},
                timeout=30)
            if r.status_code != 200:
                break
            data = r.json()
            res = data.get("results", []) or []
            for o in res:
                if o.get("status") == "cancelled":
                    continue
                for pay in (o.get("payments") or []):
                    if (pay.get("status") or "").lower() in ("approved", "authorized", "in_process"):
                        payment_ids.append(pay.get("id"))
            offset += limit
            if offset >= data.get("paging", {}).get("total", 0) or not res:
                break
        except Exception:
            break

    payment_ids = list({p for p in payment_ids if p})

    # 2) Buscar /collections/{id} em paralelo
    def _fetch_one(pid):
        try:
            resp = requests.get(f"{ML_API_BASE}/collections/{pid}", headers=headers, timeout=15)
            if resp.status_code != 200:
                return None
            d = resp.json()
            release_iso = d.get("money_release_date")
            net_val     = float(d.get("net_received_amount") or 0)
            if not release_iso or net_val <= 0:
                return None
            try:
                release_dt = pd.to_datetime(release_iso).tz_convert(_tz).date()
            except Exception:
                try:
                    release_dt = pd.to_datetime(release_iso).date()
                except Exception:
                    return None
            if release_dt < _hoje:
                return None
            return (release_dt, net_val)
        except Exception:
            return None

    rows = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_fetch_one, pid): pid for pid in payment_ids}
        for f in as_completed(futs):
            r = f.result()
            if r:
                rows.append({"data": r[0], "valor": r[1]})

    if not rows:
        return pd.DataFrame(columns=["data", "valor"])
    df = pd.DataFrame(rows)
    df = df.groupby("data", as_index=False)["valor"].sum().sort_values("data")
    return df

@st.cache_data(ttl=900, show_spinner=False)
def get_repasses_passados(user_id, token_hash, token, dias=30):
    """
    Repasses (net_received_amount) que JÁ foram liberados nos últimos `dias`.
    Mesma mecânica de get_recebimentos_futuros, mas com money_release_date no
    passado. Base para a média móvel usada no Caixa Projetado.
    Retorna DataFrame: data (date), valor (float), agrupado por dia.
    """
    from datetime import datetime, timedelta
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import zoneinfo
    _tz = zoneinfo.ZoneInfo("America/Sao_Paulo")
    _hoje = datetime.now(_tz).date()
    _ini  = _hoje - timedelta(days=dias)
    _from = (_hoje - timedelta(days=dias + 20)).strftime("%Y-%m-%dT00:00:00.000-03:00")
    _to   = (_hoje + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000-03:00")
    headers = {"Authorization": f"Bearer {token}"}

    payment_ids = []
    offset, limit = 0, 50
    while True:
        try:
            r = requests.get(f"{ML_API_BASE}/orders/search", headers=headers,
                params={"seller": user_id, "order.date_created.from": _from,
                        "order.date_created.to": _to, "sort": "date_desc",
                        "offset": offset, "limit": limit}, timeout=30)
            if r.status_code != 200:
                break
            data = r.json()
            res = data.get("results", []) or []
            for o in res:
                if o.get("status") == "cancelled":
                    continue
                for pay in (o.get("payments") or []):
                    if (pay.get("status") or "").lower() in ("approved", "authorized"):
                        payment_ids.append(pay.get("id"))
            offset += limit
            if offset >= data.get("paging", {}).get("total", 0) or not res:
                break
        except Exception:
            break

    payment_ids = list({p for p in payment_ids if p})

    def _fetch_one(pid):
        try:
            resp = requests.get(f"{ML_API_BASE}/collections/{pid}", headers=headers, timeout=15)
            if resp.status_code != 200:
                return None
            d = resp.json()
            release_iso = d.get("money_release_date")
            net_val     = float(d.get("net_received_amount") or 0)
            status      = (d.get("status") or "").lower()
            # só repasses de venda liberados (ignora estornos/chargebacks/reembolsos)
            if not release_iso or net_val <= 0 or status not in ("approved", "accredited"):
                return None
            try:
                release_dt = pd.to_datetime(release_iso).tz_convert(_tz).date()
            except Exception:
                release_dt = pd.to_datetime(release_iso).date()
            if release_dt < _ini or release_dt >= _hoje:   # só os últimos `dias`, no passado
                return None
            return (release_dt, net_val)
        except Exception:
            return None

    rows = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_fetch_one, pid): pid for pid in payment_ids}
        for f in as_completed(futs):
            res = f.result()
            if res:
                rows.append({"data": res[0], "valor": res[1]})

    if not rows:
        return pd.DataFrame(columns=["data", "valor"])
    df = pd.DataFrame(rows).groupby("data", as_index=False)["valor"].sum().sort_values("data")
    return df


def projetar_caixa(caixa_inicial, piso_diario, saidas_por_dia=None, horizonte_dias=90,
                   recebimentos_por_dia=None, data_inicio=None):
    """Hoje até D+7: calendário; D+8 em diante: estimativa, sem sobreposição."""
    from zoneinfo import ZoneInfo
    hoje = data_inicio or datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    saidas_por_dia = saidas_por_dia or {}
    recebimentos_por_dia = recebimentos_por_dia or {}
    linhas, saldo = [], float(caixa_inicial)
    for i in range(horizonte_dias):
        d = hoje + timedelta(days=i)
        entra = float(recebimentos_por_dia.get(d, 0.0)) if i < 8 else float(piso_diario)
        sai = float(saidas_por_dia.get(d, 0.0))
        saldo += entra - sai
        linhas.append({"data": d, "entra": entra, "sai": sai,
                       "fluxo": entra - sai, "saldo": saldo,
                       "origem": "Programado" if i < 8 else "Estimado"})
    return pd.DataFrame(linhas)

@st.cache_data(ttl=1800, show_spinner=False)
def get_custos_devolucao(order_ids_tuple, token_hash, token):
    """Custo original e custo líquido da devolução, por pedido."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not order_ids_tuple:
        return {}
    claims, _, _ = get_claims_por_pedidos(order_ids_tuple, token_hash, token)
    headers = {"Authorization": f"Bearer {token}"}
    tarefas = []
    for order_id, items in claims.items():
        for claim in items:
            claim_id = claim.get("id")
            if claim_id:
                tarefas.append((order_id, claim_id))

    def consultar(tarefa):
        order_id, claim_id = tarefa
        try:
            resp = requests.get(
                f"{ML_API_BASE}/post-purchase/v1/claims/{claim_id}/charges/return-cost",
                headers=headers, timeout=15,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("currency_id") == "BRL":
                    liquido = max(float(data.get("amount") or 0), 0)

                    # O shipment da devolução preserva o custo original mesmo
                    # quando a cobrança foi posteriormente reembolsada.
                    original = 0.0
                    ret = requests.get(
                        f"{ML_API_BASE}/post-purchase/v2/claims/{claim_id}/returns",
                        headers=headers, timeout=15,
                    )
                    if ret.status_code == 200:
                        ret_data = ret.json() or {}
                        shipment_ids = [s.get("shipment_id") for s in (ret_data.get("shipments") or [])
                                        if s.get("shipment_id") and s.get("type") in (None, "return")]
                        old_shipping = ret_data.get("shipping") or {}
                        if old_shipping.get("id"):
                            shipment_ids.append(old_shipping["id"])
                        for shipment_id in set(shipment_ids):
                            cost_resp = requests.get(
                                f"{ML_API_BASE}/shipments/{shipment_id}/costs",
                                headers={**headers, "x-format-new": "true"}, timeout=15,
                            )
                            if cost_resp.status_code == 200:
                                original += sum(max(float(s.get("cost") or 0), 0)
                                                for s in (cost_resp.json().get("senders") or []))

                    situacao = "reembolsado" if original > 0 and liquido == 0 else (
                        "cobrado" if liquido > 0 else "gratis")
                    return order_id, {"amount": liquido, "original_amount": original,
                                      "status": situacao, "confirmed": True}
        except (requests.RequestException, ValueError, TypeError):
            pass
        return order_id, {"amount": 0.0, "original_amount": 0.0,
                          "status": "nao_confirmado", "confirmed": False}

    custos = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        for future in as_completed([executor.submit(consultar, t) for t in tarefas]):
            order_id, info = future.result()
            if order_id in custos:
                custos[order_id]["amount"] += info["amount"]
                custos[order_id]["original_amount"] += info["original_amount"]
                if info["status"] == "reembolsado":
                    custos[order_id]["status"] = "reembolsado"
            else:
                custos[order_id] = info
    return custos


def parse_orders(orders, fretes=None, reembolsados=None, shipments_info=None, custos_devolucao=None):
    import pandas as pd
    
    fretes         = fretes or {}
    reembolsados   = reembolsados or {}
    shipments_info = shipments_info or {}
    custos_devolucao = custos_devolucao or {}
    rows = []
    
    # Status de envio que indicam que o produto SAIU e foi DEVOLVIDO (alinhado com painel ML)
    # not_delivered fica fora — ML conta como cancelamento (não chegou no destinatário)
    _SHIPPED_STATUSES = {"shipped", "delivered", "ready_to_ship"}
    
    for order in orders:
        order_id    = order.get("id", "")
        status      = order.get("status", "")
        date        = pd.to_datetime(order.get("date_created", ""), errors="coerce")
        shipping    = order.get("shipping", {}) or {}
        shipping_id = shipping.get("id", 0)
        # Prioriza shipping.status do shipments_info (vem do /shipments), fallback pro embedded
        _sinfo      = shipments_info.get(shipping_id, {}) if shipping_id else {}
        ship_status = (_sinfo.get("status") or shipping.get("status") or "").lower()
        rev_fee     = float(_sinfo.get("reverse_fee") or 0)
        custo_dev = custos_devolucao.get(str(order_id))
        if isinstance(custo_dev, dict):
            custo_dev_val = float(custo_dev.get("amount") or 0)
            custo_dev_original = float(custo_dev.get("original_amount") or 0)
            custo_dev_status = custo_dev.get("status", "nao_confirmado")
            custo_dev_ok = bool(custo_dev.get("confirmed"))
        else:
            custo_dev_val = float(custo_dev if custo_dev is not None else rev_fee)
            custo_dev_original = custo_dev_val
            custo_dev_status = "cobrado" if custo_dev_val > 0 else "nao_confirmado"
            custo_dev_ok = custo_dev_val > 0
        paid_amount = float(order.get("paid_amount") or 0)
        reemb_val   = float(reembolsados.get(str(order_id), 0) or 0)
        
        # Cancelada = status cancelled OU reembolso total (>= 90% do valor pago)
        cancelada   = status in ["cancelled"] or (reemb_val > 0 and paid_amount > 0 and reemb_val >= paid_amount * 0.9)
        
        # Categoria: aprovada / cancelada (não saiu) / devolvida (saiu e voltou)
        # Sinais de devolução: shipping.status indica que saiu OU houve frete reverso
        if not cancelada:
            categoria = "aprovada"
        elif ship_status in _SHIPPED_STATUSES or rev_fee > 0:
            categoria = "devolvida"
        else:
            categoria = "cancelada"
        
        itens = order.get("order_items", [])
        for item_idx, item in enumerate(itens):
            sku        = (item.get("item", {}).get("seller_sku", "") or "").strip()
            produto    = (item.get("item", {}).get("title", "") or "")[:50]
            qty        = int(item.get("quantity", 1) or 1)
            unit_price = float(item.get("unit_price", 0) or 0)
            
            # ==========================================
            # INÍCIO DA NOVA LÓGICA DE CANCELADOS
            # ==========================================
            if cancelada:
                receita = unit_price * qty  # MANTÉM A RECEITA para o card "Canceladas" não zerar
                sale_fee = 0.0
                frete = 0.0
                
                # O endpoint da claim informa o valor cobrado do vendedor.
                # Zero confirmado é gratuito; nunca substituir pelo frete de ida.
                # O custo é do pedido: lançar uma vez, mesmo com vários itens.
                if item_idx == 0:
                    frete = custo_dev_val
                
                # O repasse do ML é apenas o débito do frete reverso (prejuízo)
                total_ml = -frete
                
            else:
                # Lógica original para vendas aprovadas
                sale_fee   = abs(float(item.get("sale_fee", 0) or 0)) * qty
                frete      = float(fretes.get(shipping_id, 0) or 0)
                receita    = unit_price * qty
                total_ml   = receita - sale_fee - frete
            # ==========================================
            # FIM DA NOVA LÓGICA
            # ==========================================

            rows.append({
                "Venda": str(order_id), "Data": date, "Status": status,
                "SKU": sku, "Produto": produto, "Quantidade": qty,
                "Receita Bruta": receita, "Taxas ML": sale_fee,
                "Frete": frete, "Total ML": total_ml,
                "Cancelada": cancelada,
                "Categoria": categoria,
                "Reembolsado": reemb_val,
                "Frete reverso original": custo_dev_original if categoria == "devolvida" else 0.0,
                "Situação frete reverso": custo_dev_status if categoria == "devolvida" else "",
                "Frete reverso confirmado": custo_dev_ok if categoria == "devolvida" else True,
            })

    return pd.DataFrame(rows) if rows else pd.DataFrame()

_MOTIVOS_RECLAMACAO = {
    "PNR": "Produto não recebido",
    "PDD": "Produto diferente / com defeito",
    "CS":  "Compra cancelada",
}

def _motivo_amigavel(reason_id):
    """Traduz o reason_id da claim (ex.: PDD9528) pro rótulo amigável da categoria."""
    if not reason_id:
        return "—"
    prefixo = "".join(c for c in str(reason_id) if c.isalpha())
    return _MOTIVOS_RECLAMACAO.get(prefixo, str(reason_id))

def montar_ranking_reclamacoes(orders, claims_por_pedido, min_vendas=15):
    """
    Cruza as reclamações (claims) com os pedidos pra construir o índice de
    reclamação por anúncio: reclamações ÷ vendas aprovadas × 100.

    claims_por_pedido vem de get_claims_por_pedidos: dict {order_id: [claims]}.
    Como cada claim já chegou associada ao pedido que a gente mesmo pediu
    (resource_id={pedido} na busca), o cruzamento é direto: order_id -> order_items
    do pedido (já temos, sem chamada extra) -> item_id.

    Se um pedido tiver mais de um anúncio (carrinho com itens diferentes do mesmo
    vendedor), a reclamação é contada pra todos os itens daquele pedido — é raro,
    mas fica sinalizado no motivo pra você saber que pode ser ambíguo.
    """
    from collections import Counter

    # 1) Mapa order_id -> itens do pedido + se a venda foi aprovada
    ordem_itens = {}
    for o in orders:
        oid      = str(o.get("id", ""))
        aprovada = o.get("status") not in ("cancelled",)
        itens = []
        for it in o.get("order_items", []):
            item = it.get("item", {}) or {}
            itens.append({
                "item_id": item.get("id"),
                "titulo":  (item.get("title") or "")[:60],
                "sku":     (item.get("seller_sku") or "").strip(),
            })
        ordem_itens[oid] = {"aprovada": aprovada, "itens": itens}

    # 2) Vendas aprovadas por anúncio (em nº de pedidos — mesma base usada na taxa)
    vendas = {}
    for info in ordem_itens.values():
        if not info["aprovada"]:
            continue
        for it in info["itens"]:
            iid = it["item_id"]
            if not iid:
                continue
            v = vendas.setdefault(iid, {"pedidos": 0, "titulo": it["titulo"], "sku": it["sku"]})
            v["pedidos"] += 1

    # 3) Reclamações por anúncio
    reclamacoes = {}
    for oid, claims in claims_por_pedido.items():
        oid  = str(oid)
        info = ordem_itens.get(oid)
        if not info or not info["itens"]:
            continue
        for c in claims:
            motivo = _motivo_amigavel(c.get("reason_id"))
            for it in info["itens"]:
                iid = it["item_id"]
                if not iid:
                    continue
                r = reclamacoes.setdefault(iid, {"n": 0, "motivos": Counter()})
                r["n"] += 1
                r["motivos"][motivo] += 1

    # 4) Monta a tabela final
    linhas = []
    for iid in set(vendas.keys()) | set(reclamacoes.keys()):
        v = vendas.get(iid, {"pedidos": 0, "titulo": "—", "sku": "—"})
        r = reclamacoes.get(iid, {"n": 0, "motivos": Counter()})
        pedidos       = v["pedidos"]
        n_reclamacoes = r["n"]
        taxa      = (n_reclamacoes / pedidos * 100) if pedidos else None
        motivo_top = r["motivos"].most_common(1)[0][0] if r["motivos"] else "—"
        linhas.append({
            "item_id": iid,
            "Anúncio": v["titulo"] or "—",
            "SKU": v["sku"] or "—",
            "Vendas (pedidos)": pedidos,
            "Reclamações": n_reclamacoes,
            "Taxa (%)": round(taxa, 2) if taxa is not None else None,
            "Vendas por reclamação": round(pedidos / n_reclamacoes, 1) if n_reclamacoes else None,
            "Motivo predominante": motivo_top,
            "Amostra suficiente": pedidos >= min_vendas,
        })

    df = pd.DataFrame(linhas)
    if not df.empty:
        df = df.sort_values(by=["Reclamações", "Taxa (%)"], ascending=[False, False]).reset_index(drop=True)
    return df

def apply_costs_online(df, user_id):
    if df.empty:
        return df
    df = df.copy()
    sb = get_supabase()
    custos_df  = load_custos(user_id)
    regime_df  = load_regime(user_id)
    fifo_hist  = load_fifo_consumo(user_id)
    correcoes  = {r: v["custo_unitario"] for r, v in load_correcoes(user_id).items()}
    FIFO_CORTE = pd.Timestamp("2026-05-20", tz="UTC")

    def aliquota_para_data(data):
        if regime_df.empty: return 0.0
        validos = regime_df[pd.to_datetime(regime_df["vigencia"], utc=True) <= data]
        return float(validos.iloc[-1]["aliquota"]) / 100 if not validos.empty else 0.0

    def custo_por_vigencia(sku, data):
        if custos_df.empty: return 0.0
        sk = custos_df[custos_df["sku"] == sku].copy()
        if sk.empty: return 0.0
        sk["vigencia"] = pd.to_datetime(sk["vigencia"], utc=True, errors="coerce")
        validos = sk[sk["vigencia"].isna() | (sk["vigencia"] <= data)]
        return float(validos.iloc[-1]["custo_produto"]) if not validos.empty else 0.0

    custos_out = custos_df.copy()
    novos_fifo = {}
    df["Custo Unitário"] = 0.0
    df["Custo Total"]    = 0.0
    df["Imposto"]        = 0.0
    df["Lucro"]          = 0.0
    df["Margem %"]       = 0.0
    df["FIFO"]           = False
    df["Corrigido"]      = False

    df_sorted = df.sort_values("Data").reset_index(drop=True)
    for idx, row in df_sorted.iterrows():
        venda_id  = str(row["Venda"])
        sku       = str(row["SKU"]).strip()
        qty       = int(row["Quantidade"])
        data      = pd.to_datetime(row["Data"], utc=True)
        cancelada = row["Cancelada"]

        if venda_id in correcoes:
            custo_unit = float(correcoes[venda_id])
            df_sorted.at[idx, "Corrigido"] = True
        elif venda_id in fifo_hist:
            custo_unit = float(fifo_hist[venda_id].get("custo_unitario", 0))
            df_sorted.at[idx, "FIFO"] = True
        elif data >= FIFO_CORTE and not cancelada:
            lotes = custos_out[(custos_out["sku"] == sku) & (custos_out["qtd_disponivel"] > 0)].sort_values("vigencia", na_position="first")
            if lotes.empty:
                # Sem lote disponível — usa custo por vigência da data da venda
                custo_unit = custo_por_vigencia(sku, data)
            else:
                qtd_rest, custo_tot = qty, 0.0
                for lidx in lotes.index:
                    if qtd_rest <= 0: break
                    qtd_lote  = float(custos_out.at[lidx, "qtd_disponivel"])
                    c_lote    = float(custos_out.at[lidx, "custo_produto"])
                    consumido = min(qtd_rest, qtd_lote)
                    custo_tot += consumido * c_lote
                    nova_qtd   = qtd_lote - consumido
                    custos_out.at[lidx, "qtd_disponivel"] = nova_qtd if nova_qtd > 0 else -1
                    qtd_rest  -= consumido
                custo_unit = custo_tot / qty if qty > 0 else 0.0
                novos_fifo[venda_id] = {"sku": sku, "qtd": qty, "custo_unitario": custo_unit, "fifo": True}
                df_sorted.at[idx, "FIFO"] = True
        else:
            custo_unit = custo_por_vigencia(sku, data)

        df_sorted.at[idx, "Custo Unitário"] = custo_unit
        aliquota   = aliquota_para_data(data)
        imposto    = row["Receita Bruta"] * aliquota if not cancelada else 0.0
        custo_tot  = custo_unit * qty if not cancelada else 0.0
        lucro      = row["Total ML"] - custo_tot - imposto
        margem     = (lucro / row["Receita Bruta"] * 100) if row["Receita Bruta"] > 0 and not cancelada else 0.0
        df_sorted.at[idx, "Imposto"]     = imposto
        df_sorted.at[idx, "Custo Total"] = custo_tot
        df_sorted.at[idx, "Lucro"]       = lucro
        df_sorted.at[idx, "Margem %"]    = margem

    if novos_fifo:
        sb.table("fifo_consumo").upsert(
            [{"user_id": user_id, "venda_id": vid, **d} for vid, d in novos_fifo.items()],
            on_conflict="user_id,venda_id").execute()
        # Atualiza qtd_disponivel apenas dos lotes que foram efetivamente consumidos agora
        lotes_alterados = custos_out[custos_out["qtd_disponivel"] != custos_df["qtd_disponivel"]]
        if not lotes_alterados.empty:
            save_custos_batch(user_id, lotes_alterados)

    return df_sorted.sort_values("Data", ascending=False).reset_index(drop=True)


# ═══════════════════════════════════════════════════════════════════════════
# ███  SHOPEE — bloco isolado  ██████████████████████████████████████████████
# ═══════════════════════════════════════════════════════════════════════════
# Tudo que diz respeito à Shopee vive entre este cabeçalho e o marcador
# "FIM DO BLOCO SHOPEE". Nada aqui escreve nas tabelas do fluxo Mercado Livre:
# a única leitura compartilhada é `custos_sku` (somente leitura) e a única
# escrita é em `shopee_tokens`.
#
# Referências da API:
#   Host ............: https://partner.shopeemobile.com
#   Assinatura ......: HMAC-SHA256 do partner_key sobre uma base string
#   access_token ....: ~4 horas (renovado automaticamente)
#   refresh_token ...: ~30 dias sem uso (aí precisa reautorizar a loja)
# ═══════════════════════════════════════════════════════════════════════════


class ShopeeError(RuntimeError):
    """Erro devolvido pela API da Shopee (campo `error` preenchido na resposta)."""

    def __init__(self, error: str, message: str, path: str):
        self.error = error
        self.message = message
        self.path = path
        super().__init__(f"[{path}] {error}: {message}")


HOST = "https://partner.shopeemobile.com"

# Limites impostos pela própria API — não são escolhas nossas.
MAX_JANELA_DIAS = 15      # get_order_list aceita no máximo ~15 dias por chamada
MAX_ORDER_SN_LOTE = 50    # get_order_detail aceita no máximo 50 order_sn por chamada
MAX_PAGE_SIZE = 100

TIMEOUT = 20


# =========================================================
# ASSINATURA
# =========================================================
def _assinar(partner_key: str, base_string: str) -> str:
    return hmac.new(
        partner_key.encode("utf-8"),
        base_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _sign_public(partner_id: int, partner_key: str, path: str, ts: int) -> str:
    """Endpoints públicos (auth): partner_id + path + timestamp."""
    return _assinar(partner_key, f"{partner_id}{path}{ts}")


def _sign_shop(
    partner_id: int, partner_key: str, path: str, ts: int, access_token: str, shop_id: int
) -> str:
    """Endpoints de loja: partner_id + path + timestamp + access_token + shop_id."""
    return _assinar(partner_key, f"{partner_id}{path}{ts}{access_token}{shop_id}")


# =========================================================
# CLIENTE
# =========================================================
class ShopeeClient:
    """
    Uso típico:

        cli = ShopeeClient(partner_id, partner_key, shop_id,
                           access_token=tok, refresh_token=ref,
                           on_token_refresh=salvar_no_supabase)
        pedidos = cli.listar_pedidos(inicio, fim)

    `on_token_refresh(access_token, refresh_token, expira_em)` é chamado sempre
    que o cliente renova o token sozinho. É por ali que você persiste — o módulo
    não grava nada por conta própria.
    """

    def __init__(
        self,
        partner_id: int,
        partner_key: str,
        shop_id: int | None = None,
        access_token: str = "",
        refresh_token: str = "",
        on_token_refresh: Callable[[str, str, int], None] | None = None,
    ):
        self.partner_id = int(partner_id)
        self.partner_key = partner_key
        self.shop_id = int(shop_id) if shop_id else None
        self.access_token = access_token or ""
        self.refresh_token = refresh_token or ""
        self.on_token_refresh = on_token_refresh
        self._sess = requests.Session()

    # ---------- infraestrutura de request ----------
    def _request(
        self,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        publico: bool = False,
        _retentativa: bool = False,
    ) -> dict:
        ts = int(time.time())
        query: dict[str, Any] = {"partner_id": self.partner_id, "timestamp": ts}

        if publico:
            query["sign"] = _sign_public(self.partner_id, self.partner_key, path, ts)
        else:
            if not (self.access_token and self.shop_id):
                raise ShopeeError("no_auth", "Loja não autorizada (falta access_token/shop_id).", path)
            query["sign"] = _sign_shop(
                self.partner_id, self.partner_key, path, ts, self.access_token, self.shop_id
            )
            query["access_token"] = self.access_token
            query["shop_id"] = self.shop_id

        if params:
            query.update(params)

        url = f"{HOST}{path}"
        if body is None:
            resp = self._sess.get(url, params=query, timeout=TIMEOUT)
        else:
            resp = self._sess.post(url, params=query, json=body, timeout=TIMEOUT)

        try:
            data = resp.json()
        except ValueError:
            raise ShopeeError("resposta_invalida", resp.text[:300], path)

        erro = (data.get("error") or "").strip()
        if erro:
            # Token vencido: renova uma vez e repete. Se falhar de novo, propaga.
            if not _retentativa and not publico and _token_expirado(erro):
                self.renovar_token()
                return self._request(path, params, body, publico, _retentativa=True)
            raise ShopeeError(erro, data.get("message", ""), path)

        return data

    # ---------- autorização ----------
    def url_autorizacao(self, redirect_uri: str) -> str:
        """URL para o vendedor autorizar a loja. Abre no navegador, ele aprova,
        e a Shopee redireciona pro redirect_uri com ?code=...&shop_id=..."""
        path = "/api/v2/shop/auth_partner"
        ts = int(time.time())
        sign = _sign_public(self.partner_id, self.partner_key, path, ts)
        return (
            f"{HOST}{path}?partner_id={self.partner_id}&timestamp={ts}"
            f"&sign={sign}&redirect={redirect_uri}"
        )

    def trocar_code_por_token(self, code: str, shop_id: int) -> dict:
        """Troca o `code` do redirect pelos tokens iniciais."""
        path = "/api/v2/auth/token/get"
        data = self._request(
            path,
            body={"code": code, "shop_id": int(shop_id), "partner_id": self.partner_id},
            publico=True,
        )
        self.shop_id = int(shop_id)
        return self._guardar_tokens(data)

    def renovar_token(self) -> dict:
        """Usa o refresh_token para obter um access_token novo."""
        if not self.refresh_token or not self.shop_id:
            raise ShopeeError("no_refresh", "Sem refresh_token ou shop_id para renovar.", "refresh")
        path = "/api/v2/auth/access_token/get"
        data = self._request(
            path,
            body={
                "refresh_token": self.refresh_token,
                "shop_id": self.shop_id,
                "partner_id": self.partner_id,
            },
            publico=True,
        )
        return self._guardar_tokens(data)

    def _guardar_tokens(self, data: dict) -> dict:
        self.access_token = data.get("access_token", "") or self.access_token
        self.refresh_token = data.get("refresh_token", "") or self.refresh_token
        expira_em = int(time.time()) + int(data.get("expire_in", 14400) or 14400)
        if self.on_token_refresh:
            try:
                self.on_token_refresh(self.access_token, self.refresh_token, expira_em)
            except Exception:
                # Persistir é responsabilidade de quem chamou; falha ali não
                # pode derrubar a requisição que está em andamento.
                pass
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expira_em": expira_em,
        }

    # ---------- pedidos ----------
    def listar_order_sn(
        self,
        inicio: datetime,
        fim: datetime,
        status: str = "",
        campo_data: str = "create_time",
    ) -> list[str]:
        """
        Lista os order_sn do período. Fatiar em janelas de 15 dias é obrigatório:
        a API rejeita intervalos maiores, então isso não é otimização, é requisito.
        """
        path = "/api/v2/order/get_order_list"
        encontrados: list[str] = []

        for jan_ini, jan_fim in _janelas(inicio, fim, MAX_JANELA_DIAS):
            cursor = ""
            while True:
                params = {
                    "time_range_field": campo_data,
                    "time_from": int(jan_ini.timestamp()),
                    "time_to": int(jan_fim.timestamp()),
                    "page_size": MAX_PAGE_SIZE,
                    "cursor": cursor,
                }
                if status:
                    params["order_status"] = status

                resp = self._request(path, params=params).get("response", {}) or {}
                for o in resp.get("order_list", []) or []:
                    sn = o.get("order_sn")
                    if sn:
                        encontrados.append(sn)

                if not resp.get("more"):
                    break
                cursor = resp.get("next_cursor", "") or ""
                if not cursor:
                    break

        # A mesma venda pode reaparecer na borda de duas janelas.
        return list(dict.fromkeys(encontrados))

    def detalhar_pedidos(self, order_sns: Iterable[str]) -> list[dict]:
        """
        Detalhe dos pedidos, em lotes de 50 (limite da API).

        Só pedimos campos NÃO sensíveis. O app está com "Access to Sensitive
        Data: No access" no console, então `buyer_username` e
        `recipient_address` fariam a chamada falhar ou voltar vazios — e a v1
        não precisa de dado do comprador para calcular margem.
        """
        path = "/api/v2/order/get_order_detail"
        campos = ",".join(
            [
                "item_list",
                "pay_time",
                "total_amount",
                "shipping_carrier",
                "actual_shipping_fee",
                "order_status",
                "cancel_reason",
            ]
        )
        saida: list[dict] = []
        for lote in _lotes(list(order_sns), MAX_ORDER_SN_LOTE):
            resp = self._request(
                path,
                params={"order_sn_list": ",".join(lote), "response_optional_fields": campos},
            ).get("response", {}) or {}
            saida.extend(resp.get("order_list", []) or [])
        return saida

    # ---------- ads (CPC / Shopee Ads) ----------
    def gasto_ads(self, d_ini: date, d_fim: date) -> float:
        """
        Gasto total com Shopee Ads (CPC) no período, em R$.

        Endpoint: /api/v2/ads/get_all_cpc_ads_daily_performance
        As datas vão no formato DD-MM-YYYY e a API limita a janela, então
        fatiamos de 30 em 30 dias — mesma lógica das janelas de pedidos.

        Requer que o módulo "Ads" esteja habilitado na autorização do app.
        Se não estiver, a Shopee devolve erro de permissão e o ShopeeError
        sobe para quem chamou decidir o que mostrar.
        """
        path = "/api/v2/ads/get_all_cpc_ads_daily_performance"
        total = 0.0
        atual = d_ini
        while atual <= d_fim:
            fatia_fim = min(atual + timedelta(days=29), d_fim)
            data = self._request(
                path,
                params={
                    "start_date": atual.strftime("%d-%m-%Y"),
                    "end_date": fatia_fim.strftime("%d-%m-%Y"),
                },
            ).get("response", {}) or {}

            # A Shopee já devolveu esse bloco como dict e como lista,
            # dependendo da região/versão. Aceitamos os dois.
            if isinstance(data, list):
                linhas = data
            else:
                linhas = data.get("shop_all_cpc_ads_daily_performance") or []
                if not linhas:
                    for v in data.values():
                        if isinstance(v, list):
                            linhas = v
                            break

            for linha in linhas or []:
                if isinstance(linha, dict):
                    total += _num(linha.get("expense"))

            atual = fatia_fim + timedelta(days=1)

        return round(total, 2)

    def escrow_por_pedido(self, order_sns: Iterable[str]) -> dict[str, dict]:
        """
        Detalhe financeiro (comissão, taxa de serviço, frete, valor líquido).
        É aqui que moram as taxas — o get_order_detail sozinho não traz isso.

        Existe um endpoint em lote (get_escrow_detail_batch) em algumas versões;
        como a disponibilidade varia por região, aqui vai o unitário, que sempre
        funciona. Se a sua conta tiver o batch liberado, dá pra trocar depois.
        """
        path = "/api/v2/payment/get_escrow_detail"
        saida: dict[str, dict] = {}
        for sn in order_sns:
            try:
                resp = self._request(path, params={"order_sn": sn}).get("response", {}) or {}
                saida[sn] = resp
            except ShopeeError:
                # Pedido muito novo ou cancelado pode não ter escrow ainda.
                saida[sn] = {}
        return saida


# =========================================================
# HELPERS
# =========================================================
def _token_expirado(erro: str) -> bool:
    e = (erro or "").lower()
    return "token" in e and ("expire" in e or "invalid" in e)


def _janelas(inicio: datetime, fim: datetime, dias: int):
    """Fatia [inicio, fim] em pedaços de no máximo `dias`."""
    atual = inicio
    while atual < fim:
        prox = min(atual + timedelta(days=dias), fim)
        yield atual, prox
        atual = prox


def _lotes(itens: list, tamanho: int):
    for i in range(0, len(itens), tamanho):
        yield itens[i : i + tamanho]


# =========================================================
# NORMALIZAÇÃO -> formato canônico do dashboard
# =========================================================
def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_orders_shopee(pedidos: list[dict], escrow: dict[str, dict] | None = None) -> list[dict]:
    """
    Converte a resposta da Shopee para o mesmo formato de linha que o
    `parse_orders` do Mercado Livre produz — uma linha por item vendido.

    Assim a aba Shopee fala a mesma língua do resto do dashboard, mesmo
    rodando isolada. Se um dia você quiser consolidar os dois canais, o
    trabalho já está feito.
    """
    escrow = escrow or {}
    linhas: list[dict] = []

    for p in pedidos:
        sn = p.get("order_sn", "")
        status = (p.get("order_status", "") or "").upper()
        criado = p.get("create_time") or p.get("pay_time") or 0
        data = datetime.fromtimestamp(criado) if criado else None

        cancelada = status in {"CANCELLED", "UNPAID"}
        devolvida = status in {"TO_RETURN", "RETURNED"}
        categoria = "cancelada" if cancelada else ("devolvida" if devolvida else "aprovada")

        # --- taxas do pedido inteiro, vindas do escrow ---
        renda = (escrow.get(sn, {}) or {}).get("order_income", {}) or {}
        comissao = _num(renda.get("commission_fee"))
        servico = _num(renda.get("service_fee"))
        transacao = _num(renda.get("seller_transaction_fee"))
        taxas_pedido = comissao + servico + transacao

        # Frete que efetivamente sai do seu bolso: custo real menos o que o
        # comprador pagou e menos o subsídio da Shopee. Nunca negativo.
        frete_real = _num(renda.get("actual_shipping_fee"))
        frete_comprador = _num(renda.get("buyer_paid_shipping_fee"))
        rebate = _num(renda.get("shopee_shipping_rebate"))
        frete_pedido = max(frete_real - frete_comprador - rebate, 0.0)

        itens = p.get("item_list", []) or []
        # Rateia taxas e frete (que vêm por pedido) entre os itens, proporcional
        # à receita de cada um. Sem isso, pedido com 2+ itens distorce a margem.
        receitas = [
            _num(i.get("model_discounted_price") or i.get("model_original_price"))
            * int(i.get("model_quantity_purchased", 1) or 1)
            for i in itens
        ]
        receita_total = sum(receitas) or 1.0

        for item, receita in zip(itens, receitas):
            peso = receita / receita_total
            qtd = int(item.get("model_quantity_purchased", 1) or 1)
            sku = (item.get("model_sku") or item.get("item_sku") or "").strip()

            if cancelada:
                # Espelha a regra do ML: mantém a receita para o card de
                # canceladas não zerar, mas zera taxas.
                taxas_item, frete_item = 0.0, 0.0
                liquido = 0.0
            else:
                taxas_item = taxas_pedido * peso
                frete_item = frete_pedido * peso
                liquido = receita - taxas_item - frete_item

            linhas.append(
                {
                    "Venda": sn,
                    "Data": data,
                    "Status": status,
                    "SKU": sku,
                    "Produto": (item.get("item_name", "") or "")[:50],
                    "Quantidade": qtd,
                    "Receita Bruta": receita,
                    "Taxas Shopee": taxas_item,
                    "Frete": frete_item,
                    "Total Shopee": liquido,
                    "Cancelada": cancelada,
                    "Categoria": categoria,
                    "Escrow": _num(renda.get("escrow_amount")) * peso,
                }
            )

    return linhas


TABELA_TOKENS = "shopee_tokens"

# user_id provisório usado quando a loja é autorizada numa sessão que ainda não
# passou pelo login do Mercado Livre. A aba reivindica a linha depois.
SHOPEE_USER_PENDENTE = "__pendente__"


# =========================================================
# TOKENS (única escrita deste módulo)
# =========================================================
def carregar_token(sb, user_id: str) -> dict | None:
    """
    Token da loja deste usuário. Se não houver, tenta reivindicar uma
    autorização pendente — aquela feita numa sessão anterior, antes do login do
    Mercado Livre (ver o bloco de AUTH).
    """
    try:
        r = sb.table(TABELA_TOKENS).select("*").eq("user_id", user_id).limit(1).execute()
        if r.data:
            return r.data[0]
    except Exception:
        return None

    try:
        p = (sb.table(TABELA_TOKENS).select("*")
             .eq("user_id", SHOPEE_USER_PENDENTE).limit(1).execute())
        if not p.data:
            return None
        pend = p.data[0]
        salvar_token(sb, user_id, pend["shop_id"], pend["access_token"],
                     pend["refresh_token"], pend["expira_em"])
        sb.table(TABELA_TOKENS).delete().eq("user_id", SHOPEE_USER_PENDENTE).execute()
        pend["user_id"] = user_id
        return pend
    except Exception:
        return None


def salvar_token(sb, user_id: str, shop_id: int, access_token: str, refresh_token: str, expira_em: int):
    sb.table(TABELA_TOKENS).upsert(
        {
            "user_id": user_id,
            "shop_id": int(shop_id),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expira_em": int(expira_em),
            "atualizado_em": datetime.now().isoformat(),
        },
        on_conflict="user_id",
    ).execute()


# =========================================================
# CUSTOS E IMPOSTOS — leitura apenas
# =========================================================
def _aplicar_custos_impostos(sb, user_id: str, df):
    """
    Calcula custo (FIFO) e imposto para as vendas da Shopee.

    FIFO SIMULADO, sem persistência: consome os lotes em memória, do mais
    antigo para o mais novo, exatamente como o Mercado Livre faz — mas NÃO
    grava em `fifo_consumo` nem atualiza `qtd_disponivel`. É o que mantém a aba
    isolada. O efeito prático é que o custo aqui reflete os lotes que estão
    abertos no momento da consulta.

    Usa `custo_produto` puro (mesmo campo do ML), e não a soma com frete do
    fornecedor e embalagem — assim os números das duas abas são comparáveis.
    """
    df = df.copy()
    df["Custo Unit."] = 0.0
    df["Custo Total"] = 0.0
    df["Imposto"] = 0.0
    df["FIFO"] = False
    df["Sem Custo"] = True

    try:
        r = sb.table("custos_sku").select("*").eq("user_id", user_id).execute()
        custos_df = pd.DataFrame(r.data or [])
    except Exception:
        custos_df = pd.DataFrame()

    try:
        r = sb.table("regime_tributario").select("*").eq("user_id", user_id).order("vigencia").execute()
        regime_df = pd.DataFrame(r.data or [])
    except Exception:
        regime_df = pd.DataFrame()

    if not custos_df.empty:
        custos_df["vigencia"] = pd.to_datetime(custos_df["vigencia"], utc=True, errors="coerce")
        custos_df = custos_df.sort_values("vigencia", na_position="first").reset_index(drop=True)
        # cópia local de saldos: o consumo abaixo é só em memória
        saldos = custos_df["qtd_disponivel"].astype(float).copy()
    if not regime_df.empty:
        regime_df["vigencia"] = pd.to_datetime(regime_df["vigencia"], utc=True, errors="coerce")

    def aliquota(data):
        if regime_df.empty:
            return 0.0
        validos = regime_df[regime_df["vigencia"] <= data]
        return float(validos.iloc[-1]["aliquota"]) / 100 if not validos.empty else 0.0

    def custo_por_vigencia(sku, data):
        if custos_df.empty:
            return 0.0
        sk = custos_df[custos_df["sku"] == sku]
        validos = sk[sk["vigencia"].isna() | (sk["vigencia"] <= data)]
        return float(validos.iloc[-1]["custo_produto"]) if not validos.empty else 0.0

    # ordem cronológica: FIFO só faz sentido consumindo na ordem das vendas
    df = df.sort_values("Data").reset_index(drop=True)

    for idx, row in df.iterrows():
        if row["Cancelada"]:
            continue
        sku = str(row["SKU"]).strip()
        qtd = int(row["Quantidade"])
        data = pd.to_datetime(row["Data"], utc=True)

        custo_unit = 0.0
        if not custos_df.empty:
            lotes = custos_df.index[(custos_df["sku"] == sku) & (saldos > 0)].tolist()
            if lotes:
                restante, total = qtd, 0.0
                for li in lotes:
                    if restante <= 0:
                        break
                    consumido = min(restante, float(saldos.at[li]))
                    total += consumido * float(custos_df.at[li, "custo_produto"])
                    saldos.at[li] -= consumido
                    restante -= consumido
                if restante > 0:  # estoque acabou no meio: completa pela vigência
                    total += restante * custo_por_vigencia(sku, data)
                custo_unit = total / qtd if qtd else 0.0
                df.at[idx, "FIFO"] = True
            else:
                custo_unit = custo_por_vigencia(sku, data)

        imposto = float(row["Receita Bruta"]) * aliquota(data)
        df.at[idx, "Custo Unit."] = custo_unit
        df.at[idx, "Custo Total"] = custo_unit * qtd
        df.at[idx, "Imposto"] = imposto
        df.at[idx, "Sem Custo"] = custo_unit == 0

    df["Lucro"] = df["Total Shopee"] - df["Custo Total"] - df["Imposto"]
    df.loc[df["Cancelada"], ["Lucro", "Imposto", "Custo Total"]] = 0.0
    df["Margem %"] = 0.0
    ok = (~df["Cancelada"]) & (df["Receita Bruta"] > 0)
    df.loc[ok, "Margem %"] = df.loc[ok, "Lucro"] / df.loc[ok, "Receita Bruta"] * 100
    return df.sort_values("Data", ascending=False).reset_index(drop=True)


# =========================================================
# BUSCA DE PEDIDOS
# =========================================================
@st.cache_data(ttl=600, show_spinner=False)
def _buscar_vendas(_cli: ShopeeClient, inicio: datetime, fim: datetime, _cache_key: str) -> pd.DataFrame:
    """_cache_key existe só para invalidar o cache quando o token muda."""
    sns = _cli.listar_order_sn(inicio, fim)
    if not sns:
        return pd.DataFrame()
    pedidos = _cli.detalhar_pedidos(sns)
    escrow = _cli.escrow_por_pedido(sns)
    linhas = parse_orders_shopee(pedidos, escrow)
    return pd.DataFrame(linhas) if linhas else pd.DataFrame()


@st.cache_data(ttl=1800, show_spinner=False)
def _buscar_gasto_ads(_cli: ShopeeClient, d_ini: date, d_fim: date, _cache_key: str):
    """
    Gasto com Shopee Ads no período.
    Retorna (valor, erro) — erro é None quando deu certo. Nunca levanta:
    a aba precisa continuar funcionando mesmo sem permissão de Ads.
    """
    try:
        return _cli.gasto_ads(d_ini, d_fim), None
    except ShopeeError as e:
        return 0.0, str(e)
    except Exception as e:  # rede, formato inesperado, etc.
        return 0.0, str(e)


def _kpi(titulo: str, valor: str, cor: str = "#1F2937") -> str:
    return (
        f'<div class="kpi-card"><div class="kpi-title">{titulo}</div>'
        f'<div class="kpi-value" style="color:{cor};">{valor}</div></div>'
    )


def _moeda(v: float) -> str:
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# =========================================================
# RENDER
# =========================================================
def render_shopee(sb, user_id: str):
    # (o título fica dentro do hero, depois que os dados carregam — igual ao Financeiro)

    # ---------- credenciais ----------
    try:
        partner_id = st.secrets["SHOPEE_PARTNER_ID"]
        partner_key = st.secrets["SHOPEE_PARTNER_KEY"]
        redirect_uri = st.secrets["SHOPEE_REDIRECT_URI"]
    except KeyError:
        st.error(
            "Faltam credenciais nos secrets. Adicione `SHOPEE_PARTNER_ID`, "
            "`SHOPEE_PARTNER_KEY` e `SHOPEE_REDIRECT_URI` no secrets.toml."
        )
        return

    registro = carregar_token(sb, user_id)

    # ---------- resultado da autorização ----------
    # A troca do código por token acontece no bloco de AUTH, assim que a Shopee
    # redireciona — ali o código ainda é válido e a sessão é nova. Aqui só
    # mostramos o desfecho.
    # (a troca de código por token acontece no bloco de AUTH, no retorno da
    #  Shopee — aqui a loja já está conectada ou não está)

    # ---------- não conectado ----------
    if not registro:
        st.info("Nenhuma loja Shopee conectada ainda.")
        url = ShopeeClient(partner_id, partner_key).url_autorizacao(redirect_uri)
        st.link_button("Conectar loja Shopee", url, type="primary")
        st.caption(
            "Você será levado à Shopee para autorizar. A autorização vale 30 dias "
            "de inatividade — usando o painel com regularidade, ela se renova sozinha."
        )
        return

    # ---------- cliente autenticado ----------
    cli = ShopeeClient(
        partner_id, partner_key,
        shop_id=registro["shop_id"],
        access_token=registro["access_token"],
        refresh_token=registro["refresh_token"],
        on_token_refresh=lambda a, r, e: salvar_token(sb, user_id, registro["shop_id"], a, r, e),
    )

    # Avisa antes de quebrar: refresh_token vence em 30 dias de inatividade.
    atualizado = pd.to_datetime(registro.get("atualizado_em"), errors="coerce")
    if pd.notna(atualizado):
        dias_parado = (pd.Timestamp.now(tz=atualizado.tz) - atualizado).days
        if dias_parado >= 25:
            st.warning(
                f"A autorização da loja está há {dias_parado} dias sem renovar. "
                "Aos 30 dias ela expira e será preciso reconectar."
            )

    # ---------- filtro de período (mesmo da aba Financeiro) ----------
    import zoneinfo
    tz_br = zoneinfo.ZoneInfo("America/Sao_Paulo")
    agora_br = datetime.now(tz_br)
    hoje = agora_br.date()

    col_f1, col_f2, col_f3, col_f4 = st.columns([2, 1.5, 1.5, 0.5])
    with col_f1:
        periodo = st.selectbox(
            "Período", ["Hoje", "7 dias", "15 dias", "30 dias", "Personalizar"],
            index=1, key="shopee_periodo",
        )
    with col_f4:
        if st.button("🔄", key="shopee_refresh", help="Limpar cache e atualizar"):
            st.cache_data.clear()
            st.rerun()

    if periodo == "Personalizar":
        with col_f2:
            d_ini = st.date_input("De", value=hoje - timedelta(days=7), key="shopee_ini")
        with col_f3:
            d_fim = st.date_input("Até", value=hoje, key="shopee_fim")
        label_periodo = f"{d_ini.strftime('%d/%m')} – {d_fim.strftime('%d/%m/%Y')}"
    elif periodo == "Hoje":
        d_ini = d_fim = hoje
        label_periodo = f"Hoje • {hoje.strftime('%d/%m/%Y')}"
    else:
        dias = {"7 dias": 7, "15 dias": 15, "30 dias": 30}[periodo]
        d_ini, d_fim = hoje - timedelta(days=dias), hoje
        label_periodo = f"{periodo} • até {hoje.strftime('%d/%m/%Y')}"

    if d_ini > d_fim:
        st.error("A data inicial não pode ser maior que a final.")
        return

    inicio = datetime.combine(d_ini, datetime.min.time())
    fim = datetime.combine(d_fim, datetime.max.time())

    with st.spinner("Buscando pedidos na Shopee..."):
        try:
            df = _buscar_vendas(cli, inicio, fim, registro["access_token"][:12])
        except ShopeeError as e:
            st.error(f"Erro na API da Shopee: {e}")
            return

    if df.empty:
        st.info("Nenhum pedido encontrado no período.")
        return

    # ---------- custo, imposto, lucro ----------
    df = _aplicar_custos_impostos(sb, user_id, df)
    aprovadas = df[df["Categoria"] == "aprovada"]

    receita  = aprovadas["Receita Bruta"].sum()
    taxas    = aprovadas["Taxas Shopee"].sum()
    frete    = aprovadas["Frete"].sum()
    custo    = aprovadas["Custo Total"].sum()
    imposto  = aprovadas["Imposto"].sum()
    lucro    = aprovadas["Lucro"].sum()

    # ---------- gasto com Shopee Ads (ao vivo, mesmo período) ----------
    with st.spinner("Buscando gasto com Shopee Ads..."):
        ads_cost, ads_erro = _buscar_gasto_ads(
            cli, d_ini, d_fim, registro["access_token"][:12]
        )

    # Toggle: o card de ADS é clicável e liga/desliga a dedução no lucro
    if "ads_on_shopee" not in st.session_state:
        st.session_state["ads_on_shopee"] = True
    ads_on  = st.session_state["ads_on_shopee"]
    ads_eff = ads_cost if ads_on else 0.0

    lucro_total = lucro - ads_eff
    margem      = (lucro_total / receita * 100) if receita else 0.0

    # ---------- hero ----------
    canceladas_df = df[df["Cancelada"]]
    fat_cancel = canceladas_df["Receita Bruta"].sum()
    n_vendas = len(aprovadas)
    ticket = receita / n_vendas if n_vendas else 0.0
    lucro_venda = lucro_total / n_vendas if n_vendas else 0.0
    # label_periodo vem do seletor de período, lá em cima

    st.markdown(
        f'<div class="hero">'
        f'<div style="display:flex;justify-content:space-between;gap:30px;align-items:flex-start;">'
        f'<div>'
        f'<p class="hero-small">Resumo</p>'
        f'<h1 class="hero-title">Operação Shopee</h1>'
        f'<div style="background:rgba(255,255,255,.18);color:white;border:1px solid rgba(255,255,255,.35);'
        f'border-radius:999px;padding:10px 16px;font-weight:900;width:fit-content;">'
        f'Período selecionado: {label_periodo}</div>'
        f'</div>'
        f'<div style="min-width:320px;">'
        f'<div class="hero-value-label">Faturamento</div>'
        f'<div class="hero-value">R$ {receita:,.2f}</div>'
        f'</div>'
        f'</div>'
        f'</div>',
        unsafe_allow_html=True)

    def metric_card(col, title, value, sub, color):
        col.markdown(f"""<div class="metric-card" style="--accent:{color};">
            <div class="metric-title">{title}</div>
            <div class="metric-value">{value}</div>
            <div class="metric-pill">{sub}</div>
        </div>""", unsafe_allow_html=True)

    def kpi_card(col, title, value, color="#1F2937"):
        col.markdown(f"""<div style="background:#332f30;border:1px solid transparent;border-radius:14px;
                                     padding:18px 14px;text-align:center;min-height:150px;
                                     display:flex;flex-direction:column;justify-content:center;">
            <div style="font-size:13px;font-weight:800;color:#ded5d4;text-transform:uppercase;
                        letter-spacing:.25px;margin-bottom:10px;">{title}</div>
            <div style="font-size:24px;color:{color};font-weight:900;letter-spacing:-.8px;
                        line-height:1.05;white-space:nowrap;">{value}</div>
        </div>""", unsafe_allow_html=True)

    pct = lambda v: f"{v/receita*100:.1f}%" if receita else "0%"

    st.markdown('<div class="card">', unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    metric_card(c1, "Tarifas",    f"R$ {taxas:,.2f}",      pct(taxas),   "#FBBF24")
    metric_card(c2, "Custos",     f"R$ {custo:,.2f}",      pct(custo),   "#8B5CF6")
    metric_card(c3, "Impostos",   f"R$ {imposto:,.2f}",    pct(imposto), "#64748B")
    metric_card(c4, "Canceladas", f"R$ {fat_cancel:,.2f}", f"{len(canceladas_df)} vendas", "#EF4444")

    st.markdown("<br>", unsafe_allow_html=True)
    left, right = st.columns([1, 1])
    with left:
        st.markdown(f"""<div class="metric-card" style="--accent:#E5E7EB;min-height:138px;">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;">
                <div>
                    <div style="font-size:22px;font-weight:900;color:#020617;margin-bottom:12px;">Ticket Médio</div>
                    <div class="muted">De vendas</div>
                    <div style="font-size:24px;font-weight:900;color:#020617;">R$ {ticket:,.2f}</div>
                </div>
                <div>
                    <div class="muted">Lucro por venda</div>
                    <div style="font-size:24px;font-weight:900;color:#020617;">R$ {lucro_venda:,.2f}</div>
                </div>
            </div>
        </div>""", unsafe_allow_html=True)
    with right:
        box_cls = "green-box" if lucro_total >= 0 else "red-box"
        _sub_ads = "" if ads_on else " · ADS fora do cálculo"
        st.markdown(f"""<div class="{box_cls}">
            <div class="green-title">Lucro Líquido Real</div>
            <div class="green-value">R$ {lucro_total:,.2f}</div>
            <div class="green-sub">Margem real: {margem:.2f}%{_sub_ads}</div>
        </div>""", unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # KPI-cards bege
    k1, k2, k3 = st.columns(3)
    kpi_card(k1, "Receita Bruta", f"R$ {receita:,.2f}")
    kpi_card(k2, "Tarifas Shopee", f"R$ {taxas:,.2f}", "#EF4444")
    kpi_card(k3, "Frete", f"R$ {frete:,.2f}", "#EF4444")
    st.markdown("<div style='height:16px;'></div>", unsafe_allow_html=True)
    k4, k5, k6 = st.columns(3)
    kpi_card(k4, "Custo dos Produtos", f"R$ {custo:,.2f}", "#EF4444")
    kpi_card(k5, "Impostos", f"R$ {imposto:,.2f}", "#EF4444")
    kpi_card(k6, "Pedidos", f"{aprovadas['Venda'].nunique()}")
    st.markdown("<div style='height:16px;'></div>", unsafe_allow_html=True)

    # Card ADS clicável (mesmo comportamento da Operação ML) + Lucro e Margem
    k7, k8, k9 = st.columns(3)
    _ads_color    = "#EF4444" if ads_on else "#9CA3AF"
    _ads_val_html = (
        f"R$ {ads_cost:,.2f}" if ads_on
        else f"<span style='text-decoration:line-through;'>R$ {ads_cost:,.2f}</span>"
    )
    _ads_sub  = "contando no lucro" if ads_on else "ignorado no lucro"
    _chip_bg  = "#16A34A" if ads_on else "#9CA3AF"
    _chip_txt = "ON ⇋" if ads_on else "OFF ⇋"
    _border   = "#EF4444" if ads_on else "#D1D5DB"
    with k7:
        _card_html = f"""
        <style>
            body{{margin:0;padding:0;}}
            html,body{{height:100%;}}
        </style>
        <a href='#' id='ads_toggle_shopee' style='text-decoration:none;color:inherit;display:block;'>
          <div style='background:#332f30;border:1px solid {_border};border-radius:14px;
                      padding:18px 14px;text-align:center;position:relative;cursor:pointer;
                      min-height:150px;box-sizing:border-box;
                      display:flex;flex-direction:column;justify-content:center;'>
            <span style='position:absolute;top:10px;right:12px;background:{_chip_bg};color:white;
                         font-size:9px;font-weight:700;letter-spacing:.5px;padding:3px 8px;
                         border-radius:99px;text-transform:uppercase;'>{_chip_txt}</span>
            <div style='font-size:13px;font-weight:800;color:#ded5d4;text-transform:uppercase;
                        letter-spacing:.25px;margin-bottom:10px;'>ADS (Shopee Ads)</div>
            <div style='font-size:24px;color:{_ads_color};font-weight:900;letter-spacing:-.8px;
                        line-height:1.05;'>{_ads_val_html}</div>
            <div style='font-size:11px;color:#c2b9b7;margin-top:6px;'>{_ads_sub}</div>
          </div>
        </a>
        """
        _clicked = click_detector(_card_html, key=f"ads_click_shopee_{ads_on}")
        if _clicked == "ads_toggle_shopee":
            st.session_state["ads_on_shopee"] = not ads_on
            st.rerun()
    kpi_card(k8, "Lucro Real", f"R$ {lucro_total:,.2f}",
             "#059669" if lucro_total >= 0 else "#DC2626")
    kpi_card(k9, "Margem", f"{margem:.2f}%", "#B45309")

    if ads_erro:
        st.caption(
            f"⚠️ Não foi possível ler o gasto com Shopee Ads ({ads_erro}). "
            "O lucro está sem essa dedução. Se o erro for de permissão, habilite o "
            "módulo **Ads** na autorização do app e reconecte a loja."
        )

    st.markdown("<br>", unsafe_allow_html=True)

    sem_custo = aprovadas[aprovadas["Sem Custo"]]["SKU"].nunique()
    if sem_custo:
        st.warning(
            f"{sem_custo} SKU(s) vendidos na Shopee não têm custo cadastrado em Custos. "
            "A margem desses itens está superestimada."
        )

    # ---------- gráficos (mesmos do Financeiro) ----------
    daily = aprovadas.copy()
    daily["Dia"] = pd.to_datetime(daily["Data"]).dt.date
    daily_agg = daily.groupby("Dia").agg(
        Lucro=("Lucro", "sum"), Receita=("Receita Bruta", "sum"), Quantidade=("Quantidade", "sum")
    ).reset_index()
    daily_agg["Dia"] = pd.to_datetime(daily_agg["Dia"])
    media_lucro = daily_agg["Lucro"].mean() if not daily_agg.empty else 0.0
    daily_agg["Cor"] = daily_agg["Lucro"].apply(lambda x: "Acima" if x >= media_lucro else "Abaixo")

    qty_agg = daily.groupby(["Dia", "SKU"]).agg(Quantidade=("Quantidade", "sum")).reset_index()
    qty_agg["Dia"] = pd.to_datetime(qty_agg["Dia"])
    cores_sku = ["#7C3AED", "#0EA5E9", "#F59E0B", "#16A34A", "#EF4444"]
    skus = qty_agg["SKU"].unique().tolist() if not qty_agg.empty else []
    cor_map = {s: cores_sku[i % len(cores_sku)] for i, s in enumerate(skus)}
    media_sku = (qty_agg.groupby("SKU")["Quantidade"].mean().reset_index()
                 .rename(columns={"Quantidade": "Media"})) if not qty_agg.empty else pd.DataFrame()

    gc1, gc2 = st.columns(2)

    with gc1:
        st.markdown('<div class="card" style="height:100%;">', unsafe_allow_html=True)
        st.markdown("**Resumo de Vendas**")
        st.markdown(f'<div style="color:#64748B;font-size:13px;margin-bottom:16px;">{label_periodo}</div>',
                    unsafe_allow_html=True)
        qtd_unid = int(aprovadas["Quantidade"].sum())
        m1, m2 = st.columns(2)
        with m1:
            st.markdown(f"""
            <div style="margin-bottom:20px;">
                <div style="font-size:12px;font-weight:700;color:#7C3AED;">Vendas</div>
                <div style="font-size:36px;font-weight:900;color:#0F172A;line-height:1.1;">{n_vendas}</div>
                <div style="font-size:12px;color:#64748B;">{qtd_unid} unidades</div>
            </div>
            <div>
                <div style="font-size:12px;font-weight:700;color:#7C3AED;">Ticket médio</div>
                <div style="font-size:28px;font-weight:900;color:#0F172A;line-height:1.1;">R$ {ticket:,.2f}</div>
                <div style="font-size:12px;color:#64748B;">lucro/venda R$ {lucro_venda:,.2f}</div>
            </div>
            """, unsafe_allow_html=True)
        with m2:
            st.markdown(f"""
            <div style="margin-bottom:20px;">
                <div style="font-size:12px;font-weight:700;color:#EF4444;">Cancelamentos</div>
                <div style="font-size:36px;font-weight:900;color:#0F172A;line-height:1.1;">{len(canceladas_df)}</div>
                <div style="font-size:12px;color:#64748B;">R$ {fat_cancel:,.2f}</div>
            </div>
            <div>
                <div style="font-size:12px;font-weight:700;color:#16A34A;">Receita</div>
                <div style="font-size:28px;font-weight:900;color:#0F172A;line-height:1.1;">R$ {receita:,.2f}</div>
                <div style="font-size:12px;color:#7C3AED;font-weight:700;">margem {margem:.2f}%</div>
            </div>
            """, unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)
        if len(daily_agg) > 1:
            mini = alt.Chart(daily_agg).mark_area(
                interpolate="monotone",
                color=alt.Gradient(gradient="linear",
                    stops=[alt.GradientStop(color="#8B5CF666", offset=0),
                           alt.GradientStop(color="#FFFFFF00", offset=1)],
                    x1=1, x2=1, y1=1, y2=0),
                line={"color": "#7C3AED", "strokeWidth": 3}
            ).encode(
                x=alt.X("Dia:T", title=None, axis=alt.Axis(labelAngle=0, format="%d/%m", labelFontSize=10)),
                y=alt.Y("Receita:Q", title=None),
                tooltip=[alt.Tooltip("Dia:T", format="%d/%m/%Y", title="Data"),
                         alt.Tooltip("Receita:Q", format=",.2f", title="Receita")]
            ).properties(height=230)
            st.altair_chart(mini, use_container_width=True)
        else:
            st.info("Gráfico disponível com 2+ dias de dados.")
        st.markdown('</div>', unsafe_allow_html=True)

    with gc2:
        st.markdown('<div class="card" style="height:100%;">', unsafe_allow_html=True)
        st.markdown("**Resumo do Período**")
        st.markdown(f'<div style="color:#64748B;font-size:13px;margin-bottom:16px;">Quantidade vendida por dia no período selecionado — {label_periodo}</div>',
                    unsafe_allow_html=True)
        if len(qty_agg) > 1:
            dsa = daily.groupby(["Dia", "SKU"]).agg(
                Quantidade=("Quantidade", "sum"), Receita=("Receita Bruta", "sum"),
                Lucro=("Lucro", "sum"), Frete=("Frete", "sum"), Tarifa=("Taxas Shopee", "sum"),
            ).reset_index()
            dsa["Dia"] = pd.to_datetime(dsa["Dia"])
            dsa["Margem"] = (dsa["Lucro"] / dsa["Receita"].replace(0, 1) * 100).round(1)
            dsa["Receita_fmt"] = dsa["Receita"].apply(lambda x: f"R$ {x:,.2f}")
            dsa["Lucro_fmt"] = dsa["Lucro"].apply(lambda x: f"R$ {x:,.2f}")
            esc = alt.Scale(domain=skus, range=[cor_map[s] for s in skus])
            base_qty = alt.Chart(dsa)
            area_qty = base_qty.mark_area(interpolate="monotone", opacity=0.18, line=True).encode(
                x=alt.X("Dia:T", title=None, axis=alt.Axis(format="%d/%m", labelFontSize=10)),
                y=alt.Y("Quantidade:Q", title="Quantidade vendida", stack=None, axis=alt.Axis(labelFontSize=10)),
                color=alt.Color("SKU:N", scale=esc, legend=None),
            )
            pontos_qty = base_qty.mark_point(filled=True, size=70).encode(
                x="Dia:T", y="Quantidade:Q", color=alt.Color("SKU:N", scale=esc, legend=None),
                tooltip=[alt.Tooltip("Dia:T", title="Data", format="%d/%m/%Y"),
                         alt.Tooltip("SKU:N", title="SKU"),
                         alt.Tooltip("Quantidade:Q", title="Qtd vendida"),
                         alt.Tooltip("Receita_fmt:N", title="Receita"),
                         alt.Tooltip("Lucro_fmt:N", title="Lucro"),
                         alt.Tooltip("Margem:Q", title="Margem %", format=".1f")]
            )
            regras = alt.Chart(media_sku).mark_rule(strokeDash=[4, 3], strokeWidth=1.5, opacity=0.5).encode(
                y="Media:Q", color=alt.Color("SKU:N", scale=esc, legend=None))
            st.altair_chart((area_qty + pontos_qty + regras).properties(height=240), use_container_width=True)
        else:
            st.info("Gráfico disponível com 2+ dias de dados.")

        legenda = '<div style="display:flex;flex-wrap:wrap;gap:12px;margin-top:4px;">'
        for _, ms in media_sku.iterrows():
            cor = cor_map.get(ms["SKU"], "#666")
            legenda += (f'<div style="display:flex;align-items:center;gap:6px;">'
                        f'<div style="width:10px;height:10px;border-radius:50%;background:{cor};opacity:.5;"></div>'
                        f'<span style="font-size:12px;color:#64748B;font-weight:600;">'
                        f'{ms["SKU"]} (média: {ms["Media"]:.1f}/dia)</span></div>')
        st.markdown(legenda + '</div>', unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)

    # GRÁFICO LUCRO POR DIA
    st.markdown('<div class="card">', unsafe_allow_html=True)
    st.markdown('<div class="small-title">Lucro real por dia (R$)</div><br>', unsafe_allow_html=True)
    if len(daily_agg) > 1:
        daily_agg["Margem"] = (daily_agg["Lucro"] / daily_agg["Receita"].replace(0, 1) * 100).round(1)
        area_l = alt.Chart(daily_agg).mark_area(
            interpolate="monotone",
            color=alt.Gradient(gradient="linear",
                stops=[alt.GradientStop(color="#16A34A44", offset=0),
                       alt.GradientStop(color="#16A34A00", offset=1)],
                x1=1, x2=1, y1=1, y2=0)
        ).encode(x=alt.X("Dia:T", title=None), y=alt.Y("Lucro:Q", title=None))
        linha_l = alt.Chart(daily_agg).mark_line(
            interpolate="monotone", color="#16A34A", strokeWidth=3).encode(x="Dia:T", y="Lucro:Q")
        pontos_l = alt.Chart(daily_agg).mark_point(filled=True, size=80).encode(
            x=alt.X("Dia:T", title=None), y=alt.Y("Lucro:Q", title=None),
            color=alt.Color("Cor:N", scale=alt.Scale(domain=["Acima", "Abaixo"], range=["#16A34A", "#EF4444"]),
                            legend=alt.Legend(title="vs Média",
                                labelExpr="datum.label === 'Acima' ? '▲ Acima' : '▼ Abaixo'", orient="top-right")),
            tooltip=[alt.Tooltip("Dia:T", title="Data", format="%d/%m/%Y"),
                     alt.Tooltip("Lucro:Q", title="Lucro R$", format=",.2f"),
                     alt.Tooltip("Receita:Q", title="Receita R$", format=",.2f"),
                     alt.Tooltip("Quantidade:Q", title="Qtd vendida", format=",.0f"),
                     alt.Tooltip("Margem:Q", title="Margem média %", format=".1f")])
        regra_m = alt.Chart(pd.DataFrame({"media": [media_lucro]})).mark_rule(
            color="#94A3B8", strokeDash=[6, 4], strokeWidth=1.5
        ).encode(y=alt.Y("media:Q"), tooltip=[alt.Tooltip("media:Q", title="Média do período R$", format=",.2f")])
        texto_m = alt.Chart(pd.DataFrame({"media": [media_lucro], "Dia": [daily_agg["Dia"].max()]})).mark_text(
            align="right", dy=-8, fontSize=11, fontWeight=700, color="#64748B"
        ).encode(x=alt.X("Dia:T"), y=alt.Y("media:Q"), text=alt.value(f"Média: R$ {media_lucro:,.0f}"))
        st.altair_chart((area_l + linha_l + pontos_l + regra_m + texto_m).properties(height=300),
                        use_container_width=True)
    else:
        st.info("Gráfico disponível com 2+ dias de dados.")
    st.markdown('</div>', unsafe_allow_html=True)

    # MARGEM PONDERADA POR SKU
    st.markdown('<div class="card">', unsafe_allow_html=True)
    st.markdown('<div class="small-title">Margem ponderada por SKU</div>', unsafe_allow_html=True)
    st.markdown(f'<div class="muted">Faturamento, participação e margem ponderada — {label_periodo}</div><br>',
                unsafe_allow_html=True)
    sku_pond = aprovadas.groupby("SKU").agg(
        Vendas=("Venda", "count"), Unidades=("Quantidade", "sum"),
        Receita=("Receita Bruta", "sum"), Lucro=("Lucro", "sum"),
    ).reset_index()
    sku_pond["Margem %"] = (sku_pond["Lucro"] / sku_pond["Receita"].replace(0, 1) * 100).round(2)
    sku_pond["Participação %"] = (sku_pond["Receita"] / (sku_pond["Receita"].sum() or 1) * 100).round(1)
    sku_pond = sku_pond.sort_values("Receita", ascending=False).reset_index(drop=True)
    for _, sr in sku_pond.iterrows():
        cor_m = "#16A34A" if sr["Margem %"] >= 15 else "#B45309" if sr["Margem %"] >= 8 else "#DC2626"
        bar_w = min(int(sr["Participação %"] * 3), 100)
        bg_m = "#DCFCE7" if sr["Margem %"] >= 15 else "#FEF9C3" if sr["Margem %"] >= 8 else "#FEE2E2"
        st.markdown(f"""
        <div style="display:flex;align-items:center;gap:16px;padding:12px 0;border-bottom:1px solid #F1F5F9;">
            <div style="min-width:70px;font-weight:900;color:#7C3AED;font-size:15px;">{sr['SKU'] or '—'}</div>
            <div style="flex:1;">
                <div style="display:flex;justify-content:space-between;margin-bottom:4px;">
                    <span style="font-weight:700;color:#0F172A;">R$ {sr['Receita']:,.2f}</span>
                    <span style="color:#64748B;font-size:13px;">{sr['Participação %']:.1f}% do faturamento</span>
                </div>
                <div style="background:#F1F5F9;border-radius:999px;height:6px;">
                    <div style="background:#7C3AED;width:{bar_w}%;height:6px;border-radius:999px;"></div>
                </div>
            </div>
            <div style="min-width:80px;text-align:center;">
                <div style="font-size:12px;color:#64748B;font-weight:600;">Vendas / Unid</div>
                <div style="font-weight:800;color:#0F172A;">{int(sr['Vendas'])} / {int(sr['Unidades'])}</div>
            </div>
            <div style="min-width:90px;text-align:right;">
                <div style="font-size:12px;color:#64748B;font-weight:600;">Lucro</div>
                <div style="font-weight:800;color:{cor_m};">R$ {sr['Lucro']:,.2f}</div>
            </div>
            <div style="min-width:70px;text-align:right;">
                <span style="background:{bg_m};color:{cor_m};border-radius:999px;padding:4px 12px;
                             font-size:14px;font-weight:900;">{sr['Margem %']:.2f}%</span>
            </div>
        </div>""", unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    # ---------- tabela (mesmo layout da aba Financeiro) ----------
    st.markdown('<div class="card">', unsafe_allow_html=True)

    fat_total = receita or 1

    def badge(valor, total, bg, txt):
        pct = abs(valor / total * 100) if total else 0
        return (f'<span style="font-weight:700;">R$ {valor:,.2f}</span> '
                f'<span style="background:{bg};color:{txt};border-radius:999px;'
                f'padding:2px 7px;font-size:11px;font-weight:800;">{pct:.0f}%</span>')

    def margem_badge(pct, lucro=None):
        bg  = "#DCFCE7" if pct >= 15 else "#FEF9C3" if pct >= 8 else "#FEE2E2"
        txt = "#15803D" if pct >= 15 else "#854D0E" if pct >= 8 else "#DC2626"
        val = f'<span style="font-weight:700;color:{txt};">R$ {lucro:,.2f}</span> ' if lucro is not None else ""
        return (f'{val}<span style="background:{bg};color:{txt};border-radius:999px;'
                f'padding:2px 9px;font-size:12px;font-weight:800;">{pct:.1f}%</span>')

    def status_icon(s):
        s = (s or "").upper()
        if s in ("CANCELLED", "UNPAID"):
            return "❌"
        if s in ("COMPLETED", "SHIPPED", "TO_CONFIRM_RECEIVE"):
            return "🚚"
        return "⏳"

    linhas = ""
    for _, row in df.iterrows():
        cancelada = row["Cancelada"]
        bg_row = "#FFF5F5" if cancelada else "white"
        rec = row["Receita Bruta"]
        tag_custo = ('<span style="background:#EDE9FE;color:#5B21B6;border-radius:4px;'
                     'padding:1px 5px;font-size:10px;font-weight:700;">FIFO</span> ') if row.get("FIFO") else ""

        linhas += f"""<tr style="background:{bg_row};border-bottom:1px solid #F1F5F9;">
            <td style="padding:10px 8px;font-weight:800;color:#7C3AED;white-space:nowrap;">{row['SKU'] or '—'}</td>
            <td style="padding:10px 8px;color:#64748B;font-size:13px;white-space:nowrap;">{pd.to_datetime(row['Data']).strftime('%d/%m/%Y %H:%M')}</td>
            <td style="padding:10px 8px;font-size:18px;text-align:center;">{status_icon(row['Status'])}</td>
            <td style="padding:10px 8px;text-align:center;font-weight:700;">{int(row['Quantidade'])}</td>
            <td style="padding:10px 8px;font-weight:700;">{badge(rec, fat_total,'#DCFCE7','#15803D')}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else badge(row['Frete'], rec,'#DBEAFE','#1D4ED8')}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else badge(row['Taxas Shopee'], rec,'#FEF3C7','#B45309')}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else f'{tag_custo}{badge(row["Custo Total"], rec, "#EDE9FE","#6D28D9")}'}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else badge(row['Imposto'], rec,'#F1F5F9','#475569')}</td>
            <td style="padding:10px 8px;text-align:center;">{'<span style="color:#DC2626;font-weight:700;">Cancelada</span>' if cancelada else margem_badge(row.get('Margem %',0), row.get('Lucro',0))}</td>
            <td style="padding:10px 8px;color:#94A3B8;font-size:12px;white-space:nowrap;">{row['Venda']}</td>
        </tr>"""

    _th = "padding:10px 8px;font-size:11px;font-weight:800;text-transform:uppercase;"
    st.markdown(f"""<div style="overflow-x:auto;">
    <table style="width:100%;border-collapse:collapse;font-family:'Inter',sans-serif;font-size:13px;">
        <thead><tr style="background:#F8FAFC;border-bottom:2px solid #E2E8F0;">
            <th style="{_th}text-align:left;color:#64748B;">SKU</th>
            <th style="{_th}text-align:left;color:#64748B;">Data</th>
            <th style="{_th}text-align:center;color:#64748B;">Transp.</th>
            <th style="{_th}text-align:center;color:#64748B;">Qnt.</th>
            <th style="{_th}text-align:left;color:#16A34A;">Receita (=)</th>
            <th style="{_th}text-align:left;color:#1D4ED8;">Frete (-)</th>
            <th style="{_th}text-align:left;color:#B45309;">Tarifa (-)</th>
            <th style="{_th}text-align:left;color:#6D28D9;">Custo (-)</th>
            <th style="{_th}text-align:left;color:#475569;">Imposto (-)</th>
            <th style="{_th}text-align:center;color:#64748B;">M. de Contrib. (=)</th>
            <th style="{_th}text-align:left;color:#64748B;">N.º Venda</th>
        </tr></thead>
        <tbody>{linhas}</tbody>
    </table></div>""", unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

    _cols_csv = ["Venda", "Data", "SKU", "Produto", "Quantidade", "Receita Bruta",
                 "Taxas Shopee", "Frete", "Custo Total", "Imposto", "Lucro",
                 "Margem %", "Categoria"]
    st.download_button(
        "Baixar CSV",
        df[_cols_csv].to_csv(index=False).encode("utf-8-sig"),
        file_name=f"shopee_{d_ini}_{d_fim}.csv",
        mime="text/csv",
    )


# ═══════════════════════════════════════════════════════════════════════════
# ███  FIM DO BLOCO SHOPEE  █████████████████████████████████████████████████
# ═══════════════════════════════════════════════════════════════════════════

# =========================
# ESTILOS
# =========================
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap');
html,body,[class*="css"]{font-family:'Inter',sans-serif;}
.main{background:#F5F7FB;}
.block-container{padding-top:0!important;padding-bottom:2rem;max-width:1380px!important;margin:0 auto;}
header[data-testid="stHeader"]{background:transparent!important;}
/* Tema da cópia de desenvolvimento: componentes HTML legados mantêm
   as próprias cores até serem migrados e verificados individualmente. */
[data-testid="stAppViewContainer"] {background:#201d1e;}
[data-testid="stMain"] {color:#f2eeee;}
.block-container {padding-top:1.5rem!important;}
.hero {background:#332e2f!important; border:1px solid #51494a; box-shadow:none!important; border-radius:12px!important; min-height:0!important;}
.card {background:#2b2728!important; border:1px solid #484142!important; box-shadow:none!important; border-radius:12px!important;}
.small-title {color:#f2eeee!important; font-size:20px!important;}
.muted {color:#c7bebd!important;}
.metric-card {border:1px solid #51494a!important; border-radius:12px!important;}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {color:#c7bebd;}

section[data-testid="stSidebar"]{background:#262122;color:#f2eeee;}
section[data-testid="stSidebar"] [data-testid="stMarkdownContainer"]{color:#f2eeee;}
section[data-testid="stSidebar"] button{border-radius:8px;text-align:left;}
section[data-testid="stSidebar"] button[kind="primary"]{background:#514749;border-color:#655a5b;color:#fff;}
section[data-testid="stSidebar"] button[kind="secondary"]{background:transparent;border-color:transparent;color:#f2eeee;}
section[data-testid="stSidebar"] button[kind="secondary"]:hover{background:#443a3b;border-color:#675a5b;}
#MainMenu,footer{display:none!important;}
.navbar{background:linear-gradient(90deg,#1E1040 0%,#2D1B69 50%,#1E1040 100%);
        padding:0 32px;height:52px;display:flex;align-items:center;
        box-shadow:0 3px 16px rgba(109,40,217,.25);margin-bottom:20px;border-radius:0 0 12px 12px;}
.navbar-name{color:white;font-size:15px;font-weight:900;letter-spacing:1px;margin-left:10px;}
.card{background:white;border-radius:24px;padding:28px;
      box-shadow:0 8px 28px rgba(15,23,42,.08);border:1px solid #E7ECF5;margin-bottom:18px;}
.hero{background:linear-gradient(135deg,#7C3AED 0%,#8B5CF6 45%,#6D28D9 100%);
      border-radius:24px;padding:34px 38px;color:white;
      box-shadow:0 18px 45px rgba(109,40,217,.22);margin-bottom:18px;min-height:230px;}
.hero-title{font-size:48px;font-weight:900;line-height:1;margin:0 0 22px 0;letter-spacing:-1.6px;}
.hero-small{font-size:14px;font-weight:700;opacity:.95;margin-bottom:0;}
.hero-value-label{font-size:18px;font-weight:800;opacity:.98;text-align:right;}
.hero-value{font-size:60px;font-weight:900;line-height:1.05;text-align:right;letter-spacing:-2px;}
.hero-growth{color:#22C55E;font-weight:900;font-size:16px;}
.metric-card{background:#FFFFFF;border:1px dashed #D9E2F0;border-radius:16px;
             padding:24px 22px 20px 22px;min-height:155px;position:relative;overflow:hidden;}
.metric-card:after{content:"";position:absolute;height:8px;left:0;bottom:0;right:0;background:var(--accent);}
.metric-title{font-size:22px;font-weight:800;color:var(--accent);margin-bottom:12px;text-align:center;}
.metric-value{font-size:30px;font-weight:900;color:#020617;text-align:center;letter-spacing:-1px;}
.metric-pill{margin:12px auto 0 auto;width:fit-content;border-radius:999px;padding:5px 16px;
             border:1px solid #E2E8F0;color:#94A3B8;font-weight:800;font-size:14px;background:#FAFBFF;}
.kpi-card{background:#332f30;border-radius:14px;padding:18px 14px;text-align:center;
          min-height:112px;display:flex;flex-direction:column;justify-content:center;overflow:hidden;}
/* Reset do iframe do click_detector (card ADS clicável) */
iframe[title*="click_detector"], iframe[srcdoc*="ads_toggle"]{
    margin:0 !important; padding:0 !important; border:none !important;
    display:block !important; width:100% !important;
}
.kpi-title{font-size:13px;font-weight:800;color:#ded5d4;text-transform:uppercase;
           letter-spacing:.25px;margin-bottom:10px;white-space:nowrap;}
.kpi-value{font-size:clamp(20px,2.05vw,28px);font-weight:900;color:#1F2937;
           letter-spacing:-.8px;white-space:nowrap;line-height:1.05;}
.green-box{background:linear-gradient(135deg,#22C55E 0%,#16A34A 100%);color:white;
           border-radius:16px;padding:26px;box-shadow:0 18px 35px rgba(34,197,94,.22);
           min-height:138px;text-align:center;}
.red-box{background:linear-gradient(135deg,#EF4444 0%,#B91C1C 100%);color:white;
         border-radius:16px;padding:26px;box-shadow:0 18px 35px rgba(239,68,68,.18);
         min-height:138px;text-align:center;}
.green-title{font-size:24px;font-weight:900;margin-bottom:8px;}
.green-value{font-size:36px;font-weight:900;line-height:1;}
.green-sub{font-size:17px;font-weight:900;margin-top:6px;}
.small-title{font-size:26px;font-weight:900;color:#020617;margin-bottom:2px;letter-spacing:-.7px;}
.muted{color:#64748B;font-size:16px;}
.alert{background:#FFF7ED;border:1px solid #FED7AA;color:#9A3412;
       padding:14px 18px;border-radius:14px;font-weight:700;margin-bottom:16px;}
.success-box{background:#ECFDF5;border:1px solid #BBF7D0;color:#166534;
             padding:14px 18px;border-radius:14px;font-weight:700;margin-bottom:16px;}
.login-card{background:white;border-radius:24px;padding:48px;max-width:480px;
            margin:80px auto;text-align:center;box-shadow:0 8px 32px rgba(15,23,42,.1);}
div[data-baseweb="select"]>div{border-radius:12px!important;border-color:#D8E0EC!important;
    background:white!important;min-height:46px!important;
    box-shadow:0 8px 20px rgba(15,23,42,.06);font-weight:800;}

/* ── Mobile responsivo ── */
@media (max-width: 768px) {
    .block-container { padding: 0 8px 2rem 8px !important; }
    .hero { padding: 20px 18px !important; min-height: auto !important; }
    .hero-title { font-size: 32px !important; }
    .hero-value { font-size: 36px !important; }
    .card { padding: 16px !important; border-radius: 16px !important; }
    .metric-card { min-height: auto !important; padding: 16px !important; }
    .metric-title { font-size: 16px !important; }
    .metric-value { font-size: 22px !important; }
    .kpi-card { min-height: auto !important; padding: 14px 10px !important; }
    .kpi-value { font-size: 18px !important; }
    .kpi-title { font-size: 11px !important; }
    .green-box, .red-box { padding: 18px !important; }
    .green-value { font-size: 28px !important; }
    .small-title { font-size: 20px !important; }
    /* Tabelas HTML — scroll horizontal */
    div[data-testid="stMarkdownContainer"] table { font-size: 11px !important; }
    div[data-testid="stMarkdownContainer"] td,
    div[data-testid="stMarkdownContainer"] th { padding: 6px 4px !important; }
    /* Navbar */
    .navbar { padding: 0 12px !important; height: 44px !important; }
    .navbar-name { font-size: 12px !important; letter-spacing: 0.5px !important; }
}
/* Componentes legados comuns na linguagem visual do redesign. */
.metric-card {background:#332f30!important; border:1px solid #51494a!important; min-height:120px!important; padding:18px!important;}
.metric-card:after {height:3px!important;}
.metric-title {color:#ded5d4!important; font-size:13px!important; text-align:left!important; margin-bottom:12px!important;}
.metric-value {color:#f4eeee!important; font-size:26px!important; text-align:left!important;}
.metric-pill {background:#41393a!important; color:#ded4d2!important; border-color:#615455!important; margin-left:0!important; font-size:11px!important;}
.kpi-card {background:#332f30!important; border:1px solid #51494a!important;}
.kpi-title {color:#ded5d4!important;}
.kpi-value {color:#f4eeee!important;}
.hero-title {font-size:30px!important; letter-spacing:-.02em!important;}
.hero-value {font-size:40px!important; letter-spacing:-.02em!important;}
.green-box {box-shadow:none!important; background:#246644!important;}
.red-box {box-shadow:none!important; background:#873f43!important;}
/* Superfícies e texto das tabelas e cartões herdados. */
div[data-baseweb="select"] > div {background:#332f30!important; border-color:#51494a!important; box-shadow:none!important;}
[data-testid="stMarkdownContainer"] :is(div,span,td,th)[style*="color:#0F172A" i],
[data-testid="stMarkdownContainer"] :is(div,span,td,th)[style*="color:#020617" i],
[data-testid="stMarkdownContainer"] :is(div,span,td,th)[style*="color:#1F2937" i] {color:#f2eeee!important;}
[data-testid="stMarkdownContainer"] :is(div,span,td,th)[style*="color:#64748B" i] {color:#c2b9b7!important;}
[data-testid="stMarkdownContainer"] :is(div,tr,td,th)[style*="background:#F8FAFC" i],
[data-testid="stMarkdownContainer"] :is(div,tr,td,th)[style*="background:#F1F5F9" i] {background:#332f30!important;}
.hero {min-height:0!important; padding:24px!important;}
.hero > div {flex-wrap:wrap; gap:12px!important; align-items:center!important;}
.hero [style*="min-width:320px"] {min-width:0!important; margin-left:auto;}
.hero [style*="width:fit-content"] {border-radius:8px!important; font-size:12px!important; font-weight:600!important; padding:6px 10px!important;}
.card:empty {display:none!important;}
@media (min-width: 900px) { section[data-testid="stSidebar"] {width:230px!important; min-width:230px!important;} }
</style>
""", unsafe_allow_html=True)

# =========================
# =========================
# AUTH
# =========================
query_params = st.query_params
code = query_params.get("code", None)

# ── Desambiguação de callback OAuth ────────────────────────────────────────
# Mercado Livre e Shopee voltam no MESMO parâmetro ?code=. O que distingue os
# dois é que a Shopee acompanha ?shop_id=. Sem esta guarda, o código da Shopee
# seria enviado ao Mercado Livre e voltaria como invalid_grant.
#
# Guardamos no session_state (e não deixamos na URL) porque o redirect da
# Shopee pode chegar numa sessão nova: se o usuário ainda precisar logar no
# Mercado Livre, o código da Shopee sobrevive ao login e a aba o consome
# depois.
_shopee_shop_id = query_params.get("shop_id", None)
if code and _shopee_shop_id:
    # O código da Shopee vale poucos minutos e o session_state NÃO sobrevive a
    # esta navegação (sessão nova, login do ML perdido). Por isso trocamos o
    # código por token aqui mesmo e gravamos direto no Supabase, que é durável.
    #
    # Como ainda não sabemos o user_id do Mercado Livre, a linha entra como
    # PENDENTE e a aba Shopee a reivindica no primeiro acesso.
    # O desfecho é mostrado AQUI e a execução para. Não dá para adiar a
    # mensagem para a aba: o session_state morre nesta navegação, então um erro
    # guardado nele desapareceria sem deixar rastro.
    try:
        _cli = ShopeeClient(
            st.secrets["SHOPEE_PARTNER_ID"], st.secrets["SHOPEE_PARTNER_KEY"]
        )
        _dados = _cli.trocar_code_por_token(code, int(_shopee_shop_id))
        salvar_token(
            get_supabase(), SHOPEE_USER_PENDENTE, int(_shopee_shop_id),
            _dados["access_token"], _dados["refresh_token"], _dados["expira_em"],
        )
        st.query_params.clear()
        st.success("✅ Loja Shopee conectada e salva.")
        st.info(
            "Faça o login no Mercado Livre e abra a aba Shopee — ela já vai "
            "estar conectada. Este login extra acontece só desta vez."
        )
        if st.button("Continuar para o login", type="primary"):
            st.rerun()
        st.stop()
    except Exception as _e:
        st.query_params.clear()
        st.error("❌ Não foi possível conectar a loja Shopee.")
        st.code(f"{type(_e).__name__}: {_e}", language="text")
        st.caption(
            "Causas comuns: partner_id/key de TESTE no lugar dos de PRODUÇÃO, "
            "domínio de redirect diferente do cadastrado no console, ou código "
            "expirado (ele vale poucos minutos)."
        )
        if st.button("Voltar ao dashboard"):
            st.rerun()
        st.stop()
# ───────────────────────────────────────────────────────────────────────────

if code and "access_token" not in st.session_state:
    with st.spinner("Conectando com o Mercado Livre..."):
        token_data = exchange_code_for_token(code)
        if "access_token" in token_data:
            save_token(token_data)
            st.query_params.clear()
            st.rerun()
        else:
            st.error(f"Erro na autenticação: {token_data}")
            if st.button("Tentar novamente"):
                st.query_params.clear()
                st.rerun()
            st.stop()

if "access_token" not in st.session_state:
    _auth_url = get_auth_url()
    st.markdown("""<style>
    * { box-sizing: border-box; margin: 0; padding: 0; }

    html, body {
        height: 100%;
        background-color: #060d1f !important;
    }

    /* Remove padding/margin do Streamlit */
    [data-testid="stAppViewContainer"] {
        padding: 0 !important;
        background-color: #060d1f !important;
    }
    [data-testid="stAppViewBlockContainer"] {
        padding: 0 !important;
        max-width: 100% !important;
    }
    [data-testid="stVerticalBlock"] {
        gap: 0 !important;
        padding: 0 !important;
    }
    header, footer, [data-testid="stToolbar"],
    [data-testid="stDecoration"], [data-testid="stStatusWidget"] {
        display: none !important;
    }

    .login-wrap {
        position: fixed;
        inset: 0;
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        background: radial-gradient(ellipse at 50% 40%, #0a1a4a 0%, #060d1f 70%);
        gap: 36px;
    }

    .logo-img {
        width: 320px;
        max-width: 88vw;
        border-radius: 24px;
        filter: drop-shadow(0 0 40px rgba(59,130,246,0.4));
    }

    .ml-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 12px;
        background: linear-gradient(135deg, #2563EB 0%, #7C3AED 100%);
        color: white !important;
        text-decoration: none !important;
        font-family: 'Inter', sans-serif;
        font-size: 16px;
        font-weight: 700;
        padding: 16px 40px;
        border-radius: 16px;
        box-shadow: 0 8px 32px rgba(37,99,235,0.45), 0 0 0 1px rgba(255,255,255,0.1) inset;
        letter-spacing: 0.3px;
        transition: all .2s ease;
        min-width: 260px;
    }

    .ml-btn:hover {
        transform: translateY(-2px);
        box-shadow: 0 14px 40px rgba(37,99,235,0.6), 0 0 0 1px rgba(255,255,255,0.15) inset;
    }
    </style>""", unsafe_allow_html=True)

    st.markdown(f"""
    <div class="login-wrap">
        <img class="logo-img" src="data:image/png;base64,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" alt="SellerPulse" />
        <a href="{_auth_url}" class="ml-btn">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M13 10V3L4 14h7v7l9-11h-7z"/>
            </svg>
            Entrar com Mercado Livre
        </a>
    </div>
    """, unsafe_allow_html=True)
    st.stop()

# =========================
# NAVBAR (só aparece após login)
# =========================


# =========================================================
# PROMOÇÕES ML — seller-promotions API
# =========================================================
PROMO_LABELS = {
    "DEAL": "Campanha tradicional",
    "MARKETPLACE_CAMPAIGN": "Campanha cofinanciada",
    "SELLER_CAMPAIGN": "Campanha do vendedor",
    "PRICE_DISCOUNT": "Desconto individual",
    "LIGHTNING": "Oferta relâmpago",
    "DOD": "Oferta do dia",
    "VOLUME": "Desconto por quantidade",
    "PRE_NEGOTIATED": "Pré-negociada",
    "SMART": "Campanha inteligente",
    "PRICE_MATCHING": "Igualar preço",
    "PRICE_MATCHING_MELI_ALL": "Igualar preço (Meli)",
    "UNHEALTHY_STOCK": "Estoque parado (Full)",
    "SELLER_COUPON_CAMPAIGN": "Cupom do vendedor",
}

# Tipos em que o vendedor NÃO define o preço (basta aderir com o offer_id)
PROMO_SEM_PRECO = {"MARKETPLACE_CAMPAIGN", "SMART", "PRE_NEGOTIATED",
                   "PRICE_MATCHING", "PRICE_MATCHING_MELI_ALL", "UNHEALTHY_STOCK"}


def _promo_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _promo_label(tipo):
    return PROMO_LABELS.get(tipo, tipo or "-")


# Tipos que NÃO expõem a lista de anúncios em /promotions/{id}/items
PROMO_SEM_LISTA_ITENS = {"SELLER_COUPON_CAMPAIGN"}

# Status HTTP transitórios do ML — vale reenviar
_PROMO_RETRY_STATUS = {409, 425, 429, 500, 502, 503, 504}


def _promo_request(metodo, url, token, params=None, json_body=None,
                   tentativas=4, timeout=30):
    """
    Chamada à API de promoções com retry/backoff em erros transitórios
    (409 internal_capacity_conflict, 429 rate limit, 5xx).
    Retorna (response|None, erro_str|None).
    """
    espera = 1.0
    ultimo = None
    for n in range(tentativas):
        try:
            r = requests.request(metodo, url, headers=_promo_headers(token),
                                 params=params, json=json_body, timeout=timeout)
            if r.status_code in _PROMO_RETRY_STATUS and n < tentativas - 1:
                ultimo = f"HTTP {r.status_code} — {r.text[:200]}"
                time.sleep(espera)
                espera *= 2
                continue
            return r, None
        except Exception as e:
            ultimo = str(e)
            if n < tentativas - 1:
                time.sleep(espera)
                espera *= 2
                continue
    return None, ultimo


@st.cache_data(ttl=180, show_spinner=False)
def promo_campanhas_disponiveis(user_id, token):
    """GET /seller-promotions/users/{user_id} — campanhas que o vendedor pode participar."""
    r, err = _promo_request("GET", f"{ML_API_BASE}/seller-promotions/users/{user_id}",
                            token, params={"app_version": "v2"}, timeout=25)
    if r is None:
        return {"erro": err, "campanhas": []}
    if r.status_code != 200:
        return {"erro": f"HTTP {r.status_code} — {r.text[:300]}", "campanhas": []}
    data = r.json()
    campanhas = data if isinstance(data, list) else data.get("results", [])
    return {"erro": None, "campanhas": campanhas}


@st.cache_data(ttl=120, show_spinner=False)
def promo_itens_da_campanha(promotion_id, promotion_type, token, status="candidate", limite=200):
    """
    GET /seller-promotions/promotions/{id}/items
    status: candidate (pode entrar) | started | pending | finished
    Pagina com o cursor searchAfter.
    """
    if promotion_type in PROMO_SEM_LISTA_ITENS:
        return {"erro": None, "itens": [],
                "aviso": "Este tipo de campanha não expõe a lista de anúncios pela API "
                         "(a gestão é feita no painel do Mercado Livre)."}

    itens, cursor, erro = [], None, None
    while len(itens) < limite:
        params = {"promotion_type": promotion_type, "app_version": "v2",
                  "status": status, "limit": 50}
        if cursor:
            params["searchAfter"] = cursor
        r, err = _promo_request(
            "GET", f"{ML_API_BASE}/seller-promotions/promotions/{promotion_id}/items",
            token, params=params)
        if r is None:
            erro = err
            break
        if r.status_code != 200:
            erro = f"HTTP {r.status_code} — {r.text[:300]}"
            break
        data = r.json()
        lote = data.get("results", []) or []
        itens.extend(lote)
        cursor = (data.get("paging") or {}).get("searchAfter")
        if not lote or not cursor:
            break
    return {"erro": erro, "itens": itens[:limite], "aviso": None}


@st.cache_data(ttl=120, show_spinner=False)
def promo_ofertas_do_item(item_id, token):
    """GET /seller-promotions/items/{item_id} — promoções ativas e disponíveis do anúncio."""
    r, err = _promo_request("GET", f"{ML_API_BASE}/seller-promotions/items/{item_id}",
                            token, params={"app_version": "v2"}, timeout=25)
    if r is None:
        return {"erro": err, "ofertas": []}
    if r.status_code != 200:
        return {"erro": f"HTTP {r.status_code} — {r.text[:300]}", "ofertas": []}
    data = r.json()
    ofertas = data if isinstance(data, list) else data.get("results", [])
    return {"erro": None, "ofertas": ofertas}


@st.cache_data(ttl=300, show_spinner=False)
def promo_meus_anuncios(user_id, token, status="active", limite=300):
    """Lista os anúncios do vendedor (id, título, preço, estoque)."""
    ids, offset, erro = [], 0, None
    try:
        while len(ids) < limite:
            r = requests.get(f"{ML_API_BASE}/users/{user_id}/items/search",
                             headers=_promo_headers(token),
                             params={"status": status, "limit": 50, "offset": offset}, timeout=25)
            if r.status_code != 200:
                erro = f"HTTP {r.status_code} — {r.text[:200]}"
                break
            data = r.json()
            lote = data.get("results", []) or []
            ids.extend(lote)
            offset += 50
            if len(lote) < 50 or offset >= (data.get("paging", {}).get("total", 0) or 0):
                break
    except Exception as e:
        erro = str(e)
    return {"erro": erro, "itens": promo_detalhes_itens(tuple(ids[:limite]), token)}


@st.cache_data(ttl=300, show_spinner=False)
def promo_detalhes_itens(ids_tuple, token):
    """Multiget /items?ids= (lotes de 20) → dict {item_id: {...}}"""
    out = {}
    ids = list(ids_tuple)
    campos = "id,title,price,original_price,available_quantity,status,permalink,thumbnail,seller_custom_field"
    for i in range(0, len(ids), 20):
        lote = ids[i:i + 20]
        try:
            r = requests.get(f"{ML_API_BASE}/items",
                             headers=_promo_headers(token),
                             params={"ids": ",".join(lote), "attributes": campos}, timeout=25)
            if r.status_code != 200:
                continue
            for reg in r.json():
                body = reg.get("body") or {}
                if body.get("id"):
                    out[body["id"]] = body
        except Exception:
            continue
    return out


@st.cache_data(ttl=120, show_spinner=False)
def promo_offer_id_candidato(promotion_id, promotion_type, item_id, token):
    """Procura o offer_id de candidato do anúncio dentro da campanha."""
    d = promo_itens_da_campanha(promotion_id, promotion_type, token,
                                status="candidate", limite=1000)
    for it in d.get("itens", []):
        if it.get("id") == item_id:
            return it.get("offer_id")
    return None


@st.cache_data(ttl=300, show_spinner=False)
def promo_diagnostico(token):
    """Lê dados do app/usuário para ajudar a diagnosticar 403 de permissão."""
    out = {"me": None, "app": None, "erro_app": None}
    r, _ = _promo_request("GET", f"{ML_API_BASE}/users/me", token, tentativas=2, timeout=15)
    if r is not None and r.status_code == 200:
        d = r.json()
        out["me"] = {"id": d.get("id"), "nickname": d.get("nickname"),
                     "site_id": d.get("site_id"), "tags": d.get("tags")}
    r2, _ = _promo_request("GET", f"{ML_API_BASE}/applications/{CLIENT_ID}", token,
                           tentativas=2, timeout=15)
    if r2 is not None and r2.status_code == 200:
        d = r2.json()
        out["app"] = {"id": d.get("id"), "name": d.get("name"),
                      "scopes": d.get("scopes"), "permissions": d.get("permissions"),
                      "topics": d.get("notifications_topics")}
    elif r2 is not None:
        out["erro_app"] = f"HTTP {r2.status_code} — {r2.text[:200]}"
    return out


def _promo_painel_permissoes():
    """Explica o 403 do PolicyAgent e oferece reautorização."""
    st.markdown("##### Por que o Mercado Livre bloqueou (HTTP 403 · PolicyAgent)")
    st.markdown(
        "- A aplicação precisa ter a **permissão funcional de Ofertas/Promoções** "
        "habilitada em *Minhas aplicações* no painel de desenvolvedor do ML.\n"
        "- Depois de habilitar, o vendedor precisa **autorizar o app de novo** — "
        "tokens emitidos antes da mudança continuam sem a permissão de escrita.\n"
        "- Leitura (listar campanhas e anúncios elegíveis) funciona sem essa permissão; "
        "só a adesão (POST/PUT/DELETE) é bloqueada — que é exatamente o que você está vendo."
    )
    st.link_button("🔐 Reautorizar no Mercado Livre", get_auth_url(), type="primary")


def promo_incluir_item(item_id, token, promotion_id, promotion_type,
                       deal_price=None, top_deal_price=None, offer_id=None):
    """POST /seller-promotions/items/{item_id} — inclui o anúncio na promoção."""
    payload = {"promotion_id": promotion_id, "promotion_type": promotion_type}
    if offer_id:
        payload["offer_id"] = offer_id
    if deal_price is not None:
        payload["deal_price"] = round(float(deal_price), 2)
    if top_deal_price is not None:
        payload["top_deal_price"] = round(float(top_deal_price), 2)
    r, err = _promo_request("POST", f"{ML_API_BASE}/seller-promotions/items/{item_id}",
                            token, params={"app_version": "v2"}, json_body=payload)
    if r is None:
        return False, err
    ok = r.status_code in (200, 201)
    return ok, (r.json() if r.content else {}) if ok else f"HTTP {r.status_code} — {r.text[:300]}"


def promo_atualizar_preco(item_id, token, promotion_id, promotion_type,
                          deal_price, top_deal_price=None):
    """PUT /seller-promotions/items/{item_id} — atualiza o preço promocional."""
    payload = {"promotion_id": promotion_id, "promotion_type": promotion_type,
               "deal_price": round(float(deal_price), 2)}
    if top_deal_price is not None:
        payload["top_deal_price"] = round(float(top_deal_price), 2)
    r, err = _promo_request("PUT", f"{ML_API_BASE}/seller-promotions/items/{item_id}",
                            token, params={"app_version": "v2"}, json_body=payload)
    if r is None:
        return False, err
    ok = r.status_code in (200, 201)
    return ok, (r.json() if r.content else {}) if ok else f"HTTP {r.status_code} — {r.text[:300]}"


def promo_remover_item(item_id, token, promotion_id, promotion_type, offer_id=None):
    """DELETE /seller-promotions/items/{item_id} — tira o anúncio da promoção."""
    params = {"promotion_id": promotion_id, "promotion_type": promotion_type,
              "app_version": "v2"}
    if offer_id:
        params["offer_id"] = offer_id
    r, err = _promo_request("DELETE", f"{ML_API_BASE}/seller-promotions/items/{item_id}",
                            token, params=params)
    if r is None:
        return False, err
    ok = r.status_code in (200, 201, 204)
    return ok, "" if ok else f"HTTP {r.status_code} — {r.text[:300]}"


def _promo_limpar_cache():
    for fn in (promo_campanhas_disponiveis, promo_itens_da_campanha,
               promo_ofertas_do_item, promo_meus_anuncios, promo_detalhes_itens):
        try:
            fn.clear()
        except Exception:
            pass


def _promo_data(txt):
    if not txt:
        return "-"
    try:
        return pd.to_datetime(txt).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return str(txt)[:16]


def _promo_feedback(ok, msg, texto_ok="Feito!"):
    """Mostra sucesso/erro sem devolver DeltaGenerator (evita eco na tela)."""
    if ok:
        st.success(texto_ok)
        return
    txt = str(msg)
    if "403" in txt and "POLICIES" in txt.upper():
        st.error("HTTP 403 — o Mercado Livre bloqueou a operação por política.")
        st.caption("Detalhe: " + txt[:300])
        _promo_painel_permissoes()
    elif "409" in txt:
        st.warning("HTTP 409 — limite temporário do ML. Tente novamente em instantes.")
    else:
        st.error(txt[:500])


class _PromoSkip(Exception):
    """Interrompe apenas o bloco da aba, sem parar o resto da página."""


import contextlib


@contextlib.contextmanager
def _promo_bloco():
    try:
        yield
    except _PromoSkip:
        pass


def render_promocoes(user_id, token):
    st.markdown("## 🏷️ Central de Promoções")
    st.caption("Campanhas do Mercado Livre disponíveis para a sua conta, anúncios elegíveis e adesão via API.")

    col_a, col_b = st.columns([1, 6])
    with col_a:
        if st.button("🔄 Atualizar", use_container_width=True):
            _promo_limpar_cache()
            st.rerun()

    with st.expander("🩺 Diagnóstico de permissões (abra se receber HTTP 403)"):
        dg = promo_diagnostico(token)
        c_d1, c_d2 = st.columns(2)
        with c_d1:
            st.caption("Conta autenticada")
            st.json(dg["me"] or {"erro": "não consegui ler /users/me"})
        with c_d2:
            st.caption("Aplicação (scopes e permissões)")
            if dg["app"]:
                st.json(dg["app"])
            else:
                st.write(dg["erro_app"] or "Sem acesso a /applications/{app_id} "
                         "(só o dono da aplicação consegue ler).")
        _promo_painel_permissoes()

    res = promo_campanhas_disponiveis(user_id, token)
    if res["erro"]:
        st.error(f"Não consegui carregar as campanhas: {res['erro']}")
        st.info("Se for HTTP 409, é limite temporário do ML — tente de novo em instantes. "
                "Se for 401/403, revise o token e a permissão de ofertas do app.")
        return

    campanhas = res["campanhas"]
    if not campanhas:
        st.warning("Nenhuma campanha disponível para esta conta no momento.")
        return

    aba1, aba2, aba3 = st.tabs(["📢 Campanhas disponíveis",
                                "📦 Meus anúncios",
                                "✅ Participações ativas"])

    # ─────────────────────────────────────────────
    # ABA 1 — CAMPANHAS → ITENS CANDIDATOS → ADESÃO
    # ─────────────────────────────────────────────
    with aba1, _promo_bloco():
        linhas = []
        for c in campanhas:
            linhas.append({
                "Campanha": c.get("name") or c.get("id"),
                "Tipo": _promo_label(c.get("type")),
                "Status": c.get("status", "-"),
                "Início": _promo_data(c.get("start_date")),
                "Fim": _promo_data(c.get("finish_date")),
                "Prazo p/ aderir": _promo_data(c.get("deadline_date")),
                "Desconto ML": f'{c.get("meli_percentage") or 0}%',
                "id": c.get("id"),
                "type_raw": c.get("type"),
            })
        df_camp = pd.DataFrame(linhas)
        st.dataframe(df_camp.drop(columns=["id", "type_raw"]),
                     use_container_width=True, hide_index=True)

        opcoes = {f'{l["Campanha"]}  ·  {l["Tipo"]}  ·  {l["Status"]}': (l["id"], l["type_raw"])
                  for l in linhas}
        escolha = st.selectbox("Escolha a campanha para participar:", list(opcoes.keys()))
        promo_id, promo_type = opcoes[escolha]

        status_item = st.radio("Anúncios:", ["candidate", "started", "pending", "finished"],
                               horizontal=True, format_func=lambda s: {
                                   "candidate": "Elegíveis (podem entrar)",
                                   "started": "Participando",
                                   "pending": "Aguardando início",
                                   "finished": "Encerrados"}[s],
                               key="promo_status_item")

        with st.spinner("Buscando anúncios da campanha..."):
            dados = promo_itens_da_campanha(promo_id, promo_type, token, status=status_item)

        if dados.get("aviso"):
            st.info(dados["aviso"])
            raise _PromoSkip()
        if dados["erro"]:
            if "409" in str(dados["erro"]) or "internal_capacity" in str(dados["erro"]):
                st.warning("⏳ O Mercado Livre está limitando as consultas agora "
                           "(409 — capacidade interna). Já tentei 4 vezes com intervalo. "
                           "Clique abaixo para tentar de novo em alguns segundos.")
            else:
                st.error(f"Erro ao listar anúncios da campanha: {dados['erro']}")
            if st.button("🔁 Tentar novamente", key=f"retry_{promo_id}_{status_item}"):
                promo_itens_da_campanha.clear()
                st.rerun()
            raise _PromoSkip()
        itens = dados["itens"]
        if not itens:
            st.info("Nenhum anúncio nesse status para esta campanha.")
            raise _PromoSkip()

        detalhes = promo_detalhes_itens(tuple(i.get("id") for i in itens if i.get("id")), token)

        base = []
        for it in itens:
            iid = it.get("id")
            det = detalhes.get(iid, {})
            preco = it.get("price") or det.get("price") or 0
            orig = it.get("original_price") or det.get("original_price") or preco
            sug = (it.get("suggested_discounted_price")
                   or it.get("next_price") or it.get("discounted_price"))
            minp = it.get("min_discounted_price")
            maxp = it.get("max_discounted_price")
            base.append({
                "Incluir": False,
                "Anúncio": iid,
                "Título": (det.get("title") or "")[:70],
                "SKU": det.get("seller_custom_field") or "",
                "Estoque": det.get("available_quantity"),
                "Preço atual": float(preco or 0),
                "Preço sugerido": float(sug) if sug else None,
                "Mín. permitido": float(minp) if minp else None,
                "Máx. permitido": float(maxp) if maxp else None,
                "Preço promo": float(sug) if sug else float(preco or 0),
                "offer_id": it.get("offer_id"),
                "_orig": float(orig or 0),
            })
        df_it = pd.DataFrame(base)

        if status_item == "candidate":
            st.markdown("#### Defina os preços e marque o que quer incluir")
            c1, c2, c3 = st.columns([2, 2, 3])
            with c1:
                pct = st.number_input("Aplicar desconto (%) sobre o preço atual",
                                      min_value=0.0, max_value=90.0, value=0.0, step=1.0)
            with c2:
                if st.button("Aplicar % em todos", use_container_width=True):
                    st.session_state["promo_pct_aplicar"] = pct
                    st.rerun()
            with c3:
                st.caption("Ou edite o campo **Preço promo** linha a linha. "
                           "Deixe em branco para usar o sugerido pelo ML.")

            pct_ap = st.session_state.get("promo_pct_aplicar")
            if pct_ap:
                df_it["Preço promo"] = (df_it["Preço atual"] * (1 - pct_ap / 100)).round(2)

            sem_preco = promo_type in PROMO_SEM_PRECO
            cols_show = ["Incluir", "Anúncio", "Título", "SKU", "Estoque", "Preço atual"]
            if not sem_preco:
                cols_show += ["Preço sugerido", "Mín. permitido", "Máx. permitido", "Preço promo"]

            if sem_preco:
                st.info("Nesta campanha o desconto é definido/cofinanciado pelo Mercado Livre — "
                        "basta marcar os anúncios e confirmar a adesão.")

            edit = st.data_editor(
                df_it[cols_show],
                use_container_width=True, hide_index=True, height=420,
                disabled=[c for c in cols_show if c not in ("Incluir", "Preço promo")],
                column_config={
                    "Incluir": st.column_config.CheckboxColumn(required=True),
                    "Preço atual": st.column_config.NumberColumn(format="R$ %.2f"),
                    "Preço sugerido": st.column_config.NumberColumn(format="R$ %.2f"),
                    "Mín. permitido": st.column_config.NumberColumn(format="R$ %.2f"),
                    "Máx. permitido": st.column_config.NumberColumn(format="R$ %.2f"),
                    "Preço promo": st.column_config.NumberColumn(format="R$ %.2f", min_value=0.0),
                },
                key=f"editor_promo_{promo_id}_{promo_type}_{status_item}",
            )

            marcados = edit[edit["Incluir"] == True]  # noqa: E712
            st.markdown(f"**{len(marcados)}** anúncio(s) selecionado(s).")

            if len(marcados) and st.button("🚀 Incluir na campanha", type="primary"):
                barra = st.progress(0.0)
                ok_n, erros = 0, []
                total = len(marcados)
                for n, (_, row) in enumerate(marcados.iterrows(), start=1):
                    iid = row["Anúncio"]
                    offer_id = df_it.loc[df_it["Anúncio"] == iid, "offer_id"].iloc[0]
                    if sem_preco and not offer_id:
                        offer_id = promo_offer_id_candidato(promo_id, promo_type, iid, token)
                    preco_promo = None if sem_preco else float(row.get("Preço promo") or 0)
                    ok, resp = promo_incluir_item(
                        iid, token, promo_id, promo_type,
                        deal_price=preco_promo, offer_id=offer_id)
                    if ok:
                        ok_n += 1
                    else:
                        erros.append(f"{iid}: {resp}")
                    barra.progress(n / total)
                _promo_limpar_cache()
                if ok_n:
                    st.success(f"✅ {ok_n} anúncio(s) incluído(s) na campanha.")
                if erros:
                    st.error("Falhas:")
                    for e in erros:
                        st.write(f"• {e}")
                    if any("403" in e for e in erros):
                        _promo_painel_permissoes()
                if ok_n and not erros:
                    st.rerun()
        else:
            st.dataframe(df_it[["Anúncio", "Título", "SKU", "Estoque",
                                "Preço atual", "Preço promo"]],
                         use_container_width=True, hide_index=True)
            iid_rm = st.selectbox("Remover anúncio da campanha:",
                                  ["—"] + list(df_it["Anúncio"]), key="promo_rm_camp")
            if iid_rm != "—" and st.button("🗑️ Remover da campanha"):
                offer_id = df_it.loc[df_it["Anúncio"] == iid_rm, "offer_id"].iloc[0]
                ok, msg = promo_remover_item(iid_rm, token, promo_id, promo_type, offer_id)
                _promo_limpar_cache()
                _promo_feedback(ok, msg, "Removido.")
                if ok:
                    st.rerun()

    # ─────────────────────────────────────────────
    # ABA 2 — MEUS ANÚNCIOS → PROMOÇÕES DISPONÍVEIS
    # ─────────────────────────────────────────────
    with aba2, _promo_bloco():
        anuncios = promo_meus_anuncios(str(user_id), token)
        if anuncios["erro"]:
            st.error(anuncios["erro"])
            raise _PromoSkip()
        itens = anuncios["itens"]
        if not itens:
            st.info("Nenhum anúncio ativo encontrado.")
            raise _PromoSkip()

        busca = st.text_input("Buscar por título, MLB ou SKU", key="promo_busca")
        lista = []
        for iid, d in itens.items():
            alvo = f'{iid} {d.get("title","")} {d.get("seller_custom_field","")}'.lower()
            if busca and busca.lower() not in alvo:
                continue
            lista.append({"Anúncio": iid, "Título": (d.get("title") or "")[:70],
                          "SKU": d.get("seller_custom_field") or "",
                          "Preço": d.get("price"), "Estoque": d.get("available_quantity")})
        df_an = pd.DataFrame(lista)
        st.dataframe(df_an, use_container_width=True, hide_index=True, height=320)

        if df_an.empty:
            st.info("Nenhum anúncio encontrado para essa busca.")
            raise _PromoSkip()
        sel = st.selectbox("Ver promoções disponíveis para o anúncio:",
                           df_an["Anúncio"].tolist(),
                           format_func=lambda i: f'{i} — {itens.get(i, {}).get("title", "")[:50]}',
                           key="promo_item_sel")

        of = promo_ofertas_do_item(sel, token)
        if of["erro"]:
            st.warning(f"Não consegui ler as promoções deste anúncio: {of['erro']}")
            raise _PromoSkip()
        ofertas = of["ofertas"]
        if not ofertas:
            st.info("Este anúncio não tem promoções disponíveis nem ativas.")
            raise _PromoSkip()

        preco_atual = float(itens.get(sel, {}).get("price") or 0)
        for pos, o in enumerate(ofertas):
            tipo = o.get("type") or o.get("promotion_type")
            status = (o.get("status") or "").lower()
            with st.container(border=True):
                c1, c2, c3 = st.columns([3, 2, 2])
                with c1:
                    st.markdown(f'**{o.get("name") or _promo_label(tipo)}**')
                    st.caption(f'{_promo_label(tipo)} · status: {status or "-"} · id: {o.get("id")}')
                with c2:
                    st.caption(f'Início {_promo_data(o.get("start_date"))}')
                    st.caption(f'Fim {_promo_data(o.get("finish_date"))}')
                with c3:
                    sug = o.get("suggested_discounted_price") or o.get("price")
                    st.metric("Preço sugerido", f'R$ {float(sug):.2f}' if sug else "—")

                # índice garante chave única mesmo se o ML devolver ofertas
                # com o mesmo id/tipo (ou sem id) para o mesmo anúncio
                chave = f'{sel}_{o.get("id") or "noid"}_{tipo or "notype"}_{o.get("offer_id") or ""}_{pos}'
                # offer_id do candidato: obrigatório em SMART/LIGHTNING/DOD etc.
                offer_id = (o.get("offer_id") or o.get("candidate_id")
                            or (o.get("offer") or {}).get("id"))

                if status in ("candidate", ""):
                    if tipo in PROMO_SEM_PRECO:
                        if st.button("Participar", key=f"btn_join_{chave}", type="primary"):
                            oid = offer_id or promo_offer_id_candidato(
                                o.get("id"), tipo, sel, token)
                            if not oid:
                                st.error("Não encontrei o `offer_id` de candidato deste "
                                         "anúncio nesta campanha — o ML exige esse campo "
                                         "para aderir. Tente pela aba **Campanhas disponíveis**.")
                            else:
                                ok, msg = promo_incluir_item(sel, token, o.get("id"), tipo,
                                                             offer_id=oid)
                                _promo_limpar_cache()
                                _promo_feedback(ok, msg, "Incluído!")
                                if ok:
                                    st.rerun()
                    else:
                        cpa, cpb = st.columns([2, 1])
                        with cpa:
                            novo = st.number_input(
                                "Preço promocional", min_value=0.0,
                                value=float(o.get("suggested_discounted_price") or preco_atual),
                                step=0.01, key=f"preco_{chave}")
                        with cpb:
                            st.write("")
                            if st.button("Participar", key=f"btn_join_{chave}", type="primary"):
                                ok, msg = promo_incluir_item(sel, token, o.get("id"), tipo,
                                                            deal_price=novo,
                                                            offer_id=offer_id)
                                _promo_limpar_cache()
                                _promo_feedback(ok, msg, "Incluído!")
                                if ok:
                                    st.rerun()
                else:
                    if st.button("🗑️ Sair desta promoção", key=f"btn_out_{chave}"):
                        ok, msg = promo_remover_item(sel, token, o.get("id"), tipo,
                                                     offer_id)
                        _promo_limpar_cache()
                        _promo_feedback(ok, msg, "Removido.")
                        if ok:
                            st.rerun()

    # ─────────────────────────────────────────────
    # ABA 3 — PARTICIPAÇÕES ATIVAS
    # ─────────────────────────────────────────────
    with aba3, _promo_bloco():
        st.caption("Anúncios que já estão em campanhas (status started/pending). "
                   "A varredura consulta todas as campanhas, por isso roda sob demanda.")
        if not st.session_state.get("promo_scan_ativas"):
            if st.button("🔎 Varrer participações ativas", type="primary"):
                st.session_state["promo_scan_ativas"] = True
                st.rerun()
            raise _PromoSkip()

        linhas, falhas = [], []
        ativas = [c for c in campanhas
                  if (c.get("status") or "").lower() != "finished"
                  and c.get("type") not in PROMO_SEM_LISTA_ITENS]
        barra_scan = st.progress(0.0, text="Varrendo campanhas...")
        for n_c, c in enumerate(ativas, start=1):
            for st_i in ("started", "pending"):
                d = promo_itens_da_campanha(c.get("id"), c.get("type"), token, status=st_i, limite=100)
                if d["erro"]:
                    falhas.append(f'{c.get("name") or c.get("id")} ({st_i}): {d["erro"][:80]}')
                    continue
                time.sleep(0.2)  # respira entre chamadas para não tomar 409
                for it in d["itens"]:
                    linhas.append({
                        "Campanha": c.get("name") or c.get("id"),
                        "Tipo": _promo_label(c.get("type")),
                        "Status": st_i,
                        "Anúncio": it.get("id"),
                        "Preço promo": it.get("price"),
                        "Preço original": it.get("original_price"),
                        "promotion_id": c.get("id"),
                        "promotion_type": c.get("type"),
                        "offer_id": it.get("offer_id"),
                    })
            barra_scan.progress(n_c / max(len(ativas), 1), text=f"Varrendo campanhas... {n_c}/{len(ativas)}")
        barra_scan.empty()

        if falhas:
            with st.expander(f"⚠️ {len(falhas)} campanha(s) não puderam ser lidas agora"):
                for f in falhas:
                    st.write(f"• {f}")

        c_re1, c_re2 = st.columns([1, 5])
        with c_re1:
            if st.button("🔄 Refazer varredura"):
                promo_itens_da_campanha.clear()
                st.rerun()

        if not linhas:
            st.info("Nenhuma participação ativa no momento.")
        else:
            df_p = pd.DataFrame(linhas)
            detalhes = promo_detalhes_itens(tuple(df_p["Anúncio"].dropna().unique()), token)
            df_p["Título"] = df_p["Anúncio"].map(lambda i: (detalhes.get(i, {}).get("title") or "")[:60])
            st.dataframe(df_p[["Campanha", "Tipo", "Status", "Anúncio", "Título",
                               "Preço original", "Preço promo"]],
                         use_container_width=True, hide_index=True)

            st.markdown("##### Remover participação")
            idx = st.selectbox("Selecione:", df_p.index,
                               format_func=lambda i: f'{df_p.loc[i,"Anúncio"]} — {df_p.loc[i,"Campanha"]}',
                               key="promo_rm_ativa")
            if st.button("🗑️ Remover"):
                r = df_p.loc[idx]
                ok, msg = promo_remover_item(r["Anúncio"], token, r["promotion_id"],
                                             r["promotion_type"], r["offer_id"])
                _promo_limpar_cache()
                _promo_feedback(ok, msg, "Removido.")
                if ok:
                    st.rerun()


def painel_ao_vivo_consultar(user_id, token, dia_anterior=False):
    """Resumo de pedidos pagos; erros e respostas incompletas nunca viram zero."""
    from zoneinfo import ZoneInfo
    from decimal import Decimal, InvalidOperation
    from collections import defaultdict
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    inicio_hoje = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    inicio = inicio_hoje - timedelta(days=1) if dia_anterior else inicio_hoje
    fim = inicio_hoje - timedelta(microseconds=1) if dia_anterior else agora
    offset, limit = 0, 50
    pedidos = []
    while True:
        resposta = requests.get(f"{ML_API_BASE}/orders/search", headers={"Authorization": f"Bearer {token}"}, params={
            "seller": str(user_id), "order.date_created.from": inicio.isoformat(),
            "order.date_created.to": fim.isoformat(), "order.status": "paid",
            "sort": "date_desc", "offset": offset, "limit": limit,
        }, timeout=20)
        resposta.raise_for_status()
        dados = resposta.json()
        if not isinstance(dados, dict):
            raise ValueError("Resposta inválida de pedidos")
        itens = dados.get("results")
        paginacao = dados.get("paging") or {}
        total = paginacao.get("total")
        if not isinstance(itens, list) or not isinstance(total, int) or total < 0:
            raise ValueError("Resposta incompleta de pedidos")
        pedidos.extend(itens)
        offset += len(itens)
        if offset >= total:
            break
        if not itens or offset >= 10000:
            raise ValueError("Paginação incompleta de pedidos")
    vistos, compradores, produtos = set(), set(), defaultdict(lambda: ["", 0, Decimal("0")])
    valor, unidades, compradores_completos = Decimal("0"), 0, True
    por_hora = [Decimal("0") for _ in range(24)]
    serie_disponivel = True
    for pedido in pedidos:
        if not isinstance(pedido, dict):
            raise ValueError("Pedido inválido")
        if pedido.get("status") != "paid":
            continue
        pedido_id = pedido.get("id")
        if pedido_id is None:
            raise ValueError("Pedido sem identificador")
        if pedido_id in vistos:
            continue
        linhas = pedido.get("order_items") or []
        if not linhas:
            raise ValueError("Pedido sem itens")
        linhas_validas = []
        for linha in linhas:
            if not isinstance(linha, dict):
                raise ValueError("Item inválido")
            item = linha.get("item") or {}
            if not isinstance(item, dict):
                raise ValueError("Item inválido")
            try:
                quantidade = int(linha["quantity"])
                preco = Decimal(str(linha["unit_price"]))
            except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
                raise ValueError("Item inválido") from exc
            if not item.get("id") or quantidade < 0 or not preco.is_finite() or preco < 0:
                raise ValueError("Item inválido")
            linhas_validas.append((item, quantidade, preco * quantidade))
        vistos.add(pedido_id)
        try:
            data_pedido = datetime.fromisoformat(str(pedido["date_created"]).replace("Z", "+00:00"))
            if data_pedido.tzinfo is None:
                raise ValueError("Data sem fuso horário")
            data_pedido = data_pedido.astimezone(ZoneInfo("America/Sao_Paulo"))
        except (KeyError, TypeError, ValueError):
            serie_disponivel = False
        else:
            if data_pedido.date() != inicio.date():
                raise ValueError("Pedido fora do período consultado")
            por_hora[data_pedido.hour] += sum((linha[2] for linha in linhas_validas), Decimal("0"))
        dados_comprador = pedido.get("buyer") or {}
        comprador = dados_comprador.get("id") if isinstance(dados_comprador, dict) else None
        if comprador is None:
            compradores_completos = False
        else:
            compradores.add(comprador)
        for item, quantidade, subtotal in linhas_validas:
            valor += subtotal
            unidades += quantidade
            produto = produtos[str(item["id"])]
            produto[0] = str(item.get("title") or "Produto")
            produto[1] += quantidade
            produto[2] += subtotal
    ranking = sorted(produtos.items(), key=lambda p: (-p[1][1], -p[1][2], p[1][0], p[0]))
    return {"valor": valor, "pedidos": len(vistos), "unidades": unidades,
            "compradores": len(compradores) if compradores_completos else None,
            "produto": ranking[0][1] if ranking else None, "produto_id": ranking[0][0] if ranking else None, "por_hora": por_hora if serie_disponivel else None, "atualizado": agora,
            "user_id": str(user_id)}

def painel_ao_vivo_estoque(item_id, token):
    """Quantidade disponível informada pelo anúncio; ausência não significa zero."""
    if not item_id:
        return None
    try:
        url = f"{ML_API_BASE}/items/{urllib.parse.quote(str(item_id), safe='')}"
        resposta = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        resposta.raise_for_status()
        produto = resposta.json()
        quantidade = produto.get("available_quantity") if isinstance(produto, dict) else None
        return quantidade if isinstance(quantidade, int) and not isinstance(quantidade, bool) and quantidade >= 0 else None
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return None

# =========================
# DASHBOARD
# =========================
token    = get_token()
user_id  = st.session_state.get("user_id", "")
nickname = get_user_info(str(user_id), token).get("nickname", "Vendedor")

if "aba_ativa" not in st.session_state:
    st.session_state["aba_ativa"] = "financeiro"

abas = [("financeiro","📊 Operação ML"), ("shopee","🛍️ Operação Shopee"), ("custos","📦 Custos"), ("regime","🏛️ Regime"), ("caixa","💰 Caixa"), ("fechamento","📅 Fechamento"), ("promocoes","🏷️ Promoções")]
with st.sidebar:
    st.markdown("### SellerPulse")
    st.caption("Reobote Imports")
    st.markdown("---")
    for aba_id, aba_label in abas:
        if st.button(aba_label, use_container_width=True,
                     type="primary" if st.session_state["aba_ativa"] == aba_id else "secondary"):
            st.session_state["aba_ativa"] = aba_id
            st.rerun()
    st.markdown("---")
    if st.button("🔓 Sair", use_container_width=True):
        for k in ["access_token","refresh_token","user_id","expires_at","aba_ativa","painel_live_dados","painel_live_erro","painel_live_ontem"]:
            st.session_state.pop(k, None)
        st.rerun()

# Áreas do dashboard e do painel contextual.
_conteudo_redesign, _painel_redesign = st.columns([3.3, 1.7], gap="medium")
with _painel_redesign:
    @st.fragment(run_every="2min")
    def renderizar_painel_ao_vivo():
        from zoneinfo import ZoneInfo
        st.markdown("#### Painel ao vivo")
        st.caption("Mercado Livre · atualização a cada 2 minutos")
        agora_painel = datetime.now(ZoneInfo("America/Sao_Paulo"))
        dados = st.session_state.get("painel_live_dados")
        expirou = (not dados or dados.get("user_id") != str(user_id)
                   or dados["atualizado"].date() != agora_painel.date()
                   or (agora_painel - dados["atualizado"]).total_seconds() >= 120)
        atualizar = st.button("Atualizar agora", key="painel_live_atualizar", use_container_width=True)
        if atualizar or expirou:
            try:
                token_painel = get_token()
                if not token_painel:
                    raise ValueError("Sessão expirada")
                dados = painel_ao_vivo_consultar(user_id, token_painel)
                dados["estoque"] = painel_ao_vivo_estoque(dados.get("produto_id"), token_painel)
                st.session_state["painel_live_dados"] = dados
                st.session_state.pop("painel_live_erro", None)
                try:
                    st.session_state["painel_live_ontem"] = painel_ao_vivo_consultar(user_id, token_painel, dia_anterior=True)
                except (requests.RequestException, ValueError, TypeError, KeyError):
                    st.session_state.pop("painel_live_ontem", None)
            except (requests.RequestException, ValueError, TypeError, KeyError):
                st.session_state.pop("painel_live_dados", None)
                st.session_state.pop("painel_live_ontem", None)
                st.session_state["painel_live_erro"] = True
                dados = None
        if st.session_state.get("painel_live_erro"):
            st.warning("Não foi possível atualizar o painel. Verifique a conexão e tente novamente.")
            return
        if not dados:
            st.info("Aguardando a primeira atualização.")
            return
        st.caption("Atualizado em " + dados["atualizado"].strftime("%d/%m/%Y às %H:%M"))
        st.metric("Vendas de itens pagos hoje", _moeda(float(dados["valor"])))
        st.caption("Preço dos itens × quantidade; pode diferir do painel oficial.")
        st.markdown("**Tendência de vendas**")
        ontem = st.session_state.get("painel_live_ontem")
        serie_hoje = dados.get("por_hora")
        serie_ontem = ontem.get("por_hora") if ontem else None
        if serie_hoje is not None:
            hora_atual = dados["atualizado"].hour
            linhas = [{"Hora": h, "Valor": float(v), "Período": "Hoje"}
                      for h, v in enumerate(serie_hoje) if h <= hora_atual]
            if serie_ontem is not None:
                linhas.extend({"Hora": h, "Valor": float(v), "Período": "Ontem"}
                              for h, v in enumerate(serie_ontem))
            grafico = alt.Chart(pd.DataFrame(linhas)).mark_line(point=True).encode(
                x=alt.X("Hora:Q", scale=alt.Scale(domain=[0, 23]), axis=alt.Axis(title=None, tickCount=5)),
                y=alt.Y("Valor:Q", axis=alt.Axis(title="R$", tickCount=3)),
                color=alt.Color("Período:N", scale=alt.Scale(domain=["Hoje", "Ontem"] if serie_ontem is not None else ["Hoje"], range=["#7891ff", "#d778a4"] if serie_ontem is not None else ["#7891ff"]), legend=alt.Legend(title=None, orient="bottom", direction="horizontal")),
                tooltip=["Período:N", alt.Tooltip("Hora:Q", format="02d"), alt.Tooltip("Valor:Q", format=".2f")]
            ).properties(height=210)
            st.altair_chart(grafico, use_container_width=True)
            if serie_ontem is None:
                st.caption("Comparação com ontem indisponível no momento.")
        else:
            st.caption("Tendência indisponível: há pedidos sem horário identificável.")
        esquerda, direita = st.columns(2)
        esquerda.metric("Pedidos", str(dados["pedidos"]))
        direita.metric("Unidades", str(dados["unidades"]))
        compradores = dados["compradores"]
        esquerda.metric("Compradores identificados", str(compradores) if compradores is not None else "—")
        direita.metric("Preço médio por unidade", _moeda(float(dados["valor"] / dados["unidades"])) if dados["unidades"] else "—")
        st.caption("Visitas únicas e conversão: indisponíveis.")
        st.markdown("**Mais vendido hoje**")
        if dados["produto"]:
            titulo, quantidade, valor = dados["produto"]
            st.write(titulo)
            estoque = dados.get("estoque")
            st.caption(f"{quantidade} unidade(s) · {_moeda(float(valor))}")
            st.caption(f"Estoque do anúncio: {estoque} unidade(s)" if estoque is not None else "Estoque do anúncio indisponível")
        else:
            st.caption("Nenhum pedido pago encontrado hoje.")
    renderizar_painel_ao_vivo()
with _conteudo_redesign:
    st.markdown("<br>", unsafe_allow_html=True)

    # ══════════════════════════════════════════
    # ABA: FINANCEIRO
    # ══════════════════════════════════════════
    if st.session_state["aba_ativa"] == "financeiro":
        import zoneinfo
        tz_br    = zoneinfo.ZoneInfo("America/Sao_Paulo")
        agora_br = datetime.now(tz_br)
        hoje_str = agora_br.strftime("%Y-%m-%d")

        col_f1, col_f2, col_f3, col_f4 = st.columns([2, 1.5, 1.5, 0.5])
        with col_f1:
            periodo = st.selectbox("Período", ["Hoje","7 dias","15 dias","30 dias","Personalizar"], index=1, key="periodo_sel")
        with col_f4:
            if st.button("🔄", help="Limpar cache e atualizar"):
                st.cache_data.clear()
                st.rerun()

        # Datas personalizadas
        if periodo == "Personalizar":
            with col_f2:
                data_ini = st.date_input("De", value=agora_br.date() - timedelta(days=7), key="data_ini")
            with col_f3:
                data_fim = st.date_input("Até", value=agora_br.date(), key="data_fim")
            date_from = f"{data_ini}T00:00:00.000-03:00"
            date_to   = f"{data_fim}T23:59:59.000-03:00"
            label_periodo = f"{data_ini.strftime('%d/%m')} – {data_fim.strftime('%d/%m/%Y')}"
        elif periodo == "Hoje":
            date_from = f"{hoje_str}T00:00:00.000-03:00"
            date_to   = f"{hoje_str}T23:59:59.000-03:00"
            label_periodo = f"Hoje • {agora_br.strftime('%d/%m/%Y')}"
        else:
            dias = {"7 dias": 7, "15 dias": 15, "30 dias": 30}[periodo]
            d = agora_br - timedelta(days=dias)
            date_from = d.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")
            date_to   = agora_br.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")
            label_periodo = f"{periodo} • até {agora_br.strftime('%d/%m/%Y')}"

        with st.spinner("Buscando vendas..."):
            orders = get_orders(str(user_id), token, date_from, date_to)

        if not orders:
            st.info("Nenhuma venda encontrada no período.")
            st.stop()

        shipping_ids = tuple(sorted({o.get("shipping",{}).get("id") for o in orders if o.get("shipping",{}).get("id")}))
        token_hash   = token[-8:] if token else ""

        with st.spinner("Buscando fretes..."):
            shipments_info = fetch_shipments_batch(shipping_ids, token_hash, token)
            fretes = {sid: info.get("cost", 0.0) for sid, info in shipments_info.items()}
        # Detecta reembolsos nas orders já buscadas — sem chamada extra à API
        reembolsados = get_orders_reembolsados(orders)

        ids_devolucao = tuple(sorted(str(o.get("id")) for o in orders
            if o.get("status") == "cancelled" or str(o.get("id")) in reembolsados))
        custos_devolucao = get_custos_devolucao(ids_devolucao, token_hash, token)
        df_raw = parse_orders(orders, fretes, reembolsados, shipments_info, custos_devolucao)
        if df_raw.empty:
            st.info("Nenhuma venda encontrada.")
            st.stop()

        with st.spinner("Calculando custos e margens..."):
            df = apply_costs_online(df_raw, str(user_id))

        aprovadas   = df[~df["Cancelada"]]
        canceladas  = df[df["Cancelada"]]
        devolvidas  = df[df["Categoria"] == "devolvida"]
        faturamento = aprovadas["Receita Bruta"].sum()
        tarifas     = aprovadas["Taxas ML"].sum()
        fretes_sum  = aprovadas["Frete"].sum()
        custos      = aprovadas["Custo Total"].sum()
        impostos    = aprovadas["Imposto"].sum()

        # Gasto com ADS no mesmo período (ao vivo)
        _adv_id_fin   = get_advertiser_id(token[-8:] if token else "", token)
        _ads_from_fin = date_from[:10]  # YYYY-MM-DD
        _ads_to_fin   = date_to[:10]
        ads_cost      = fetch_ads_cost(_adv_id_fin, token[-8:] if token else "", token, _ads_from_fin, _ads_to_fin)

        # Toggle ADS no lucro (clicável no card de ADS abaixo)
        if "ads_on" not in st.session_state:
            st.session_state["ads_on"] = True
        ads_on  = st.session_state["ads_on"]
        ads_eff = ads_cost if ads_on else 0.0

        lucro_total = aprovadas["Lucro"].sum() + devolvidas["Lucro"].sum() - ads_eff
        margem_real = (lucro_total / faturamento * 100) if faturamento > 0 else 0
        # Salva lucro no session_state para uso no ROI do Caixa
        if "lucro_acumulado" not in st.session_state or periodo == "Personalizar":
            st.session_state["lucro_acumulado"] = lucro_total

        # ── Descoberta: buscar dados dos sensores (exibidos no painel de diagnóstico abaixo) ──
        _diag = None
        _sensor_erro = None
        _hist_erro = None
        try:
            _info = get_user_info(str(user_id), token) if token else {}
            if not _info:
                _sensor_erro = f"get_user_info retornou vazio (user_id={user_id}, token_ok={bool(token)})"
            if _info:
                _mk = extrair_marcadores_conta(_info)
                _snap = montar_snapshot_sensores(_mk)
                # histórico e persistência são OPCIONAIS: se a tabela não existir,
                # os sensores atuais continuam aparecendo (só não há detecção de mudança).
                _mud = {}
                try:
                    _hist = load_sensores_hist(str(user_id))
                    _mud = detectar_mudancas_sensores(_hist, _snap)
                    salvar_snapshot_sensores(str(user_id), _snap)
                except Exception as _he:
                    _hist_erro = f"{type(_he).__name__}: {_he}"
                _diag = (_mk, _snap, _mud, _info)
        except Exception as _e:
            _sensor_erro = f"Exceção ao ler /users/id: {type(_e).__name__}: {_e}"

        # HERO
        st.markdown(
            f'<div class="hero">'
            f'<div style="display:flex;justify-content:space-between;gap:30px;align-items:flex-start;">'
            f'<div>'
            f'<p class="hero-small">Resumo</p>'
            f'<h1 class="hero-title">Operação ML</h1>'
            f'<div style="background:rgba(255,255,255,.18);color:white;border:1px solid rgba(255,255,255,.35);'
            f'border-radius:999px;padding:10px 16px;font-weight:900;width:fit-content;">'
            f'Período selecionado: {label_periodo}</div>'
            f'</div>'
            f'<div style="min-width:320px;">'
            f'<div class="hero-value-label">Faturamento</div>'
            f'<div class="hero-value">R$ {faturamento:,.2f}</div>'
            f'</div>'
            f'</div>'
            f'</div>',
            unsafe_allow_html=True)


        # KPIs — metric-card estilo local (dashed border + barra colorida)
        def metric_card(col, title, value, sub, color):
            col.markdown(f"""<div class="metric-card" style="--accent:{color};">
            <div class="metric-title">{title}</div>
            <div class="metric-value">{value}</div>
            <div class="metric-pill">{sub}</div>
        </div>""", unsafe_allow_html=True)

        def kpi_card(col, title, value, color="#1F2937"):
            col.markdown(f"""<div style="background:#332f30;border:1px solid transparent;border-radius:14px;
                                     padding:18px 14px;text-align:center;min-height:150px;
                                     display:flex;flex-direction:column;justify-content:center;">
            <div style="font-size:13px;font-weight:800;color:#ded5d4;text-transform:uppercase;
                        letter-spacing:.25px;margin-bottom:10px;">{title}</div>
            <div style="font-size:24px;color:{color};font-weight:900;letter-spacing:-.8px;
                        line-height:1.05;white-space:nowrap;">{value}</div>
        </div>""", unsafe_allow_html=True)

        pct = lambda v: f"{v/faturamento*100:.1f}%" if faturamento else "0%"
        fat_cancel   = canceladas["Receita Bruta"].sum()
        ticket       = faturamento / len(aprovadas) if len(aprovadas) > 0 else 0
        lucro_venda  = lucro_total / len(aprovadas) if len(aprovadas) > 0 else 0

        st.markdown('<div class="card">', unsafe_allow_html=True)
        c1, c2, c3, c4 = st.columns(4)
        metric_card(c1, "Tarifas",    f"R$ {tarifas:,.2f}",   pct(tarifas),    "#FBBF24")
        metric_card(c2, "Custos",     f"R$ {custos:,.2f}",    pct(custos),     "#8B5CF6")
        metric_card(c3, "Impostos",   f"R$ {impostos:,.2f}",  pct(impostos),   "#64748B")
        metric_card(c4, "Canceladas", f"R$ {fat_cancel:,.2f}", f"{len(canceladas)} vendas", "#EF4444")

        st.markdown("<br>", unsafe_allow_html=True)
        left, right = st.columns([1,1])
        with left:
            st.markdown(f"""<div class="metric-card" style="--accent:#E5E7EB;min-height:138px;">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;">
                <div>
                    <div style="font-size:22px;font-weight:900;color:#020617;margin-bottom:12px;">Ticket Médio</div>
                    <div class="muted">De vendas</div>
                    <div style="font-size:24px;font-weight:900;color:#020617;">R$ {ticket:,.2f}</div>
                </div>
                <div>
                    <div class="muted">Lucro por venda</div>
                    <div style="font-size:24px;font-weight:900;color:#020617;">R$ {lucro_venda:,.2f}</div>
                </div>
            </div>
        </div>""", unsafe_allow_html=True)
        with right:
            box_cls = "green-box" if lucro_total >= 0 else "red-box"
            st.markdown(f"""<div class="{box_cls}">
            <div class="green-title">Lucro Líquido Real</div>
            <div class="green-value">R$ {lucro_total:,.2f}</div>
            <div class="green-sub">Margem real: {margem_real:.2f}%</div>
        </div>""", unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)

        # 7 KPI-cards bege em grade 3+3+1 simétrica
        k1, k2, k3 = st.columns(3)
        kpi_card(k1, "Receita Bruta",  f"R$ {faturamento:,.2f}")
        kpi_card(k2, "Taxas ML",       f"R$ {tarifas:,.2f}",    "#EF4444")
        kpi_card(k3, "Frete ML",       f"R$ {fretes_sum:,.2f}", "#EF4444")
        st.markdown("<div style='height:16px;'></div>", unsafe_allow_html=True)
        k4, k5, k6 = st.columns(3)
        # Card ADS clicável: chip ON/OFF no canto superior direito
        # Usa st_click_detector para o card inteiro virar clicável
        _ads_color = "#EF4444" if ads_on else "#9CA3AF"
        _ads_val_html = (
            f"R$ {ads_cost:,.2f}" if ads_on
            else f"<span style='text-decoration:line-through;'>R$ {ads_cost:,.2f}</span>"
        )
        _ads_sub   = "contando no lucro" if ads_on else "ignorado no lucro"
        _chip_bg   = "#16A34A" if ads_on else "#9CA3AF"
        _chip_txt  = "ON ⇋" if ads_on else "OFF ⇋"
        _border    = "#EF4444" if ads_on else "#D1D5DB"
        with k4:
            _card_html = f"""
        <style>
            body{{margin:0;padding:0;}}
            html,body{{height:100%;}}
        </style>
        <a href='#' id='ads_toggle' style='text-decoration:none;color:inherit;display:block;'>
          <div style='background:#332f30;border:1px solid {_border};border-radius:14px;
                      padding:18px 14px;text-align:center;position:relative;cursor:pointer;
                      min-height:150px;box-sizing:border-box;
                      display:flex;flex-direction:column;justify-content:center;'>
            <span style='position:absolute;top:10px;right:12px;background:{_chip_bg};color:white;
                         font-size:9px;font-weight:700;letter-spacing:.5px;padding:3px 8px;
                         border-radius:99px;text-transform:uppercase;'>{_chip_txt}</span>
            <div style='font-size:13px;font-weight:800;color:#ded5d4;text-transform:uppercase;
                        letter-spacing:.25px;margin-bottom:10px;'>ADS (Product Ads)</div>
            <div style='font-size:24px;color:{_ads_color};font-weight:900;letter-spacing:-.8px;
                        line-height:1.05;'>{_ads_val_html}</div>
            <div style='font-size:11px;color:#c2b9b7;margin-top:6px;'>{_ads_sub}</div>
          </div>
        </a>
        """
            _clicked = click_detector(_card_html, key=f"ads_click_{ads_on}")
            if _clicked == "ads_toggle":
                st.session_state["ads_on"] = not ads_on
                st.rerun()
        kpi_card(k5, "Custo Produto",  f"R$ {custos:,.2f}",     "#EF4444")
        kpi_card(k6, "Lucro Real",     f"R$ {lucro_total:,.2f}", "#059669" if lucro_total >= 0 else "#DC2626")
        st.markdown("<div style='height:16px;'></div>", unsafe_allow_html=True)
        k7, _, _ = st.columns(3)
        kpi_card(k7, "Margem",         f"{margem_real:.2f}%",   "#B45309")

        st.markdown("<br>", unsafe_allow_html=True)

        # Preparar dados dos gráficos
        daily = aprovadas.copy()
        daily["Dia"] = pd.to_datetime(daily["Data"]).dt.date
        daily_agg = daily.groupby("Dia").agg(
            Lucro=("Lucro","sum"), Receita=("Receita Bruta","sum"), Quantidade=("Quantidade","sum")
        ).reset_index()
        daily_agg["Dia"] = pd.to_datetime(daily_agg["Dia"])
        media_lucro = daily_agg["Lucro"].mean()
        daily_agg["Cor"] = daily_agg["Lucro"].apply(lambda x: "Acima" if x >= media_lucro else "Abaixo")

        qty_daily = aprovadas.copy()
        qty_daily["Dia"] = pd.to_datetime(qty_daily["Data"]).dt.date
        qty_agg = qty_daily.groupby(["Dia","SKU"]).agg(Quantidade=("Quantidade","sum")).reset_index()
        qty_agg["Dia"] = pd.to_datetime(qty_agg["Dia"])

        cores_sku = ["#7C3AED","#0EA5E9","#F59E0B","#16A34A","#EF4444"]
        skus      = qty_agg["SKU"].unique().tolist() if not qty_agg.empty else []
        cor_map   = {s: cores_sku[i % len(cores_sku)] for i, s in enumerate(skus)}
        media_sku = qty_agg.groupby("SKU")["Quantidade"].mean().reset_index().rename(columns={"Quantidade":"Media"}) if not qty_agg.empty else pd.DataFrame()

        # Layout duas colunas
        gc1, gc2 = st.columns(2)

        # ── Coluna esquerda: Resumo de Vendas ──
        with gc1:
            st.markdown('<div class="card" style="height:100%;">', unsafe_allow_html=True)
            st.markdown("**Resumo de Vendas**")
            st.markdown(f'<div style="color:#64748B;font-size:13px;margin-bottom:16px;">{label_periodo}</div>', unsafe_allow_html=True)

            # Métricas em grid 2x2
            qtd_vendas = int(aprovadas["Quantidade"].sum())
            qtd_cancel = len(canceladas)
            val_cancel = canceladas["Receita Bruta"].sum()



            m1, m2 = st.columns(2)
            with m1:
                st.markdown(f"""
            <div style="margin-bottom:20px;">
                <div style="font-size:12px;font-weight:700;color:#7C3AED;">Vendas</div>
                <div style="font-size:36px;font-weight:900;color:#0F172A;line-height:1.1;">{len(aprovadas)}</div>
                <div style="font-size:12px;color:#64748B;">{qtd_vendas} unidades</div>
            </div>
            <div>
                <div style="font-size:12px;font-weight:700;color:#7C3AED;">Ticket médio</div>
                <div style="font-size:28px;font-weight:900;color:#0F172A;line-height:1.1;">R$ {faturamento/len(aprovadas):.2f}</div>
                <div style="font-size:12px;color:#64748B;">lucro/venda R$ {lucro_total/len(aprovadas):.2f}</div>
            </div>
            """, unsafe_allow_html=True)
            with m2:
                st.markdown(f"""
            <div style="margin-bottom:20px;">
                <div style="font-size:12px;font-weight:700;color:#EF4444;">Cancelamentos</div>
                <div style="font-size:36px;font-weight:900;color:#0F172A;line-height:1.1;">{qtd_cancel}</div>
                <div style="font-size:12px;color:#64748B;">R$ {val_cancel:,.2f}</div>
            </div>
            <div>
                <div style="font-size:12px;font-weight:700;color:#16A34A;">Receita</div>
                <div style="font-size:28px;font-weight:900;color:#0F172A;line-height:1.1;">R$ {faturamento:,.2f}</div>
                <div style="font-size:12px;color:#7C3AED;font-weight:700;">margem {margem_real:.2f}%</div>
            </div>
            """, unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)

            # Mini gráfico de receita por dia — gradiente roxo estilo local
            if len(daily_agg) > 1:
                mini = alt.Chart(daily_agg).mark_area(
                    interpolate="monotone",
                    color=alt.Gradient(gradient="linear",
                        stops=[alt.GradientStop(color="#8B5CF666",offset=0),
                               alt.GradientStop(color="#FFFFFF00",offset=1)],
                        x1=1,x2=1,y1=1,y2=0),
                    line={"color":"#7C3AED","strokeWidth":3}
                ).encode(
                    x=alt.X("Dia:T", title=None, axis=alt.Axis(labelAngle=0, format="%d/%m", labelFontSize=10)),
                    y=alt.Y("Receita:Q", title=None),
                    tooltip=[alt.Tooltip("Dia:T",format="%d/%m/%Y",title="Data"),
                             alt.Tooltip("Receita:Q",format=",.2f",title="Receita")]
                ).properties(height=230)
                st.altair_chart(mini, use_container_width=True)

            st.markdown('</div>', unsafe_allow_html=True)

        # ── Coluna direita: Resumo do Período (quantidade por SKU) ──
        with gc2:
            st.markdown('<div class="card" style="height:100%;">', unsafe_allow_html=True)
            st.markdown("**Resumo do Período**")
            st.markdown(f'<div style="color:#64748B;font-size:13px;margin-bottom:16px;">Quantidade vendida por dia no período selecionado — {label_periodo}</div>', unsafe_allow_html=True)

            if len(qty_agg) > 1:
                # Enriquecer qty_agg com receita e lucro por dia/SKU para o tooltip
                daily_sku = aprovadas.copy()
                daily_sku["Dia"] = pd.to_datetime(daily_sku["Data"]).dt.date
                daily_sku_agg = daily_sku.groupby(["Dia","SKU"]).agg(
                    Quantidade=("Quantidade","sum"),
                    Receita=("Receita Bruta","sum"),
                    Lucro=("Lucro","sum"),
                    Frete=("Frete","sum"),
                    Tarifa=("Taxas ML","sum"),
                ).reset_index()
                daily_sku_agg["Dia"] = pd.to_datetime(daily_sku_agg["Dia"])
                daily_sku_agg["Margem"] = (daily_sku_agg["Lucro"] / daily_sku_agg["Receita"] * 100).round(1)
                daily_sku_agg["Receita_fmt"]   = daily_sku_agg["Receita"].apply(lambda x: f"R$ {x:,.2f}")
                daily_sku_agg["Lucro_fmt"]     = daily_sku_agg["Lucro"].apply(lambda x: f"R$ {x:,.2f}")

                base_qty = alt.Chart(daily_sku_agg)

                area_qty = base_qty.mark_area(interpolate="monotone", opacity=0.18, line=True).encode(
                    x=alt.X("Dia:T", title=None, axis=alt.Axis(format="%d/%m", labelFontSize=10)),
                    y=alt.Y("Quantidade:Q", title="Quantidade vendida", stack=None, axis=alt.Axis(labelFontSize=10)),
                    color=alt.Color("SKU:N", scale=alt.Scale(domain=skus, range=[cor_map[s] for s in skus]), legend=None),
                )
                pontos_qty = base_qty.mark_point(filled=True, size=70).encode(
                    x="Dia:T",
                    y="Quantidade:Q",
                    color=alt.Color("SKU:N", scale=alt.Scale(domain=skus, range=[cor_map[s] for s in skus]), legend=None),
                    tooltip=[
                        alt.Tooltip("Dia:T",        title="Data",     format="%d/%m/%Y"),
                        alt.Tooltip("SKU:N",         title="SKU"),
                        alt.Tooltip("Quantidade:Q",  title="Qtd vendida"),
                        alt.Tooltip("Receita_fmt:N", title="Receita"),
                        alt.Tooltip("Lucro_fmt:N",   title="Lucro"),
                        alt.Tooltip("Margem:Q",      title="Margem %", format=".1f"),
                    ]
                )
                media_rules = alt.Chart(media_sku).mark_rule(strokeDash=[4,3], strokeWidth=1.5, opacity=0.5).encode(
                    y="Media:Q",
                    color=alt.Color("SKU:N", scale=alt.Scale(domain=skus, range=[cor_map[s] for s in skus]), legend=None)
                )
                st.altair_chart((area_qty + pontos_qty + media_rules).properties(height=240), use_container_width=True)
            else:
                st.info("Gráfico disponível com 2+ dias de dados.")

            # Legenda com média por SKU
            legenda_html = '<div style="display:flex;flex-wrap:wrap;gap:12px;margin-top:4px;">'
            for _, ms in media_sku.iterrows():
                cor = cor_map.get(ms["SKU"], "#666")
                legenda_html += (f'<div style="display:flex;align-items:center;gap:6px;">'
                                 f'<div style="width:10px;height:10px;border-radius:50%;background:{cor};opacity:.5;"></div>'
                                 f'<span style="font-size:12px;color:#64748B;font-weight:600;">'
                                 f'{ms["SKU"]} (média: {ms["Media"]:.1f}/dia)</span></div>')
            legenda_html += '</div>'
            st.markdown(legenda_html, unsafe_allow_html=True)

            # Período selecionado
            data_ini_str = pd.to_datetime(daily_agg["Dia"].min()).strftime("%d/%m/%Y")
            data_fim_str = pd.to_datetime(daily_agg["Dia"].max()).strftime("%d/%m/%Y")
            n_dias = (daily_agg["Dia"].max() - daily_agg["Dia"].min()).days + 1
            st.markdown(f"""
        <div style="margin-top:16px;display:flex;align-items:center;gap:12px;">
            <span style="font-size:13px;font-weight:700;color:#64748B;">Período selecionado:</span>
            <span style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;
                         padding:8px 16px;font-size:13px;font-weight:800;color:#1E1040;">
                📅 {n_dias} dias — {data_ini_str} - {data_fim_str}
            </span>
        </div>
        """, unsafe_allow_html=True)

            st.markdown('</div>', unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)

        # ─── QUADRO COMPARATIVO SEMANAL (só quando filtro é mês completo) ───
        import calendar as _cal_sw
        try:
            _df_dt = pd.to_datetime(date_from)
            _dt_dt = pd.to_datetime(date_to)
            _ult_ref = _cal_sw.monthrange(_df_dt.year, _df_dt.month)[1]
            _eh_mes_completo_sw = (
                _df_dt.year == _dt_dt.year and _df_dt.month == _dt_dt.month
                and _df_dt.day == 1 and _dt_dt.day == _ult_ref
            )
        except Exception:
            _eh_mes_completo_sw = False

        if _eh_mes_completo_sw:
            _ano_ref, _mes_num_ref = _df_dt.year, _df_dt.month
            # Mês anterior
            if _mes_num_ref == 1:
                _ano_prev, _mes_prev = _ano_ref - 1, 12
            else:
                _ano_prev, _mes_prev = _ano_ref, _mes_num_ref - 1
            _ultimo_prev = _cal_sw.monthrange(_ano_prev, _mes_prev)[1]
            _from_prev = f"{_ano_prev}-{_mes_prev:02d}-01T00:00:00.000-03:00"
            _to_prev   = f"{_ano_prev}-{_mes_prev:02d}-{_ultimo_prev:02d}T23:59:59.000-03:00"

            with st.spinner("Buscando dados do mês anterior..."):
                _orders_prev = get_orders(str(user_id), token, _from_prev, _to_prev)
                _ship_ids_prev = tuple(sorted({o.get("shipping",{}).get("id") for o in _orders_prev if o.get("shipping",{}).get("id")}))
                _shipinfo_prev = fetch_shipments_batch(_ship_ids_prev, token[-8:] if token else "", token)
                _fretes_prev = {sid: info.get("cost", 0.0) for sid, info in _shipinfo_prev.items()}
                _reimb_prev  = get_orders_reembolsados(_orders_prev)
                _ids_dev_prev = tuple(sorted(str(o.get("id")) for o in _orders_prev
                    if o.get("status") == "cancelled" or str(o.get("id")) in _reimb_prev))
                _custos_dev_prev = get_custos_devolucao(_ids_dev_prev, token[-8:] if token else "", token)
                _df_raw_prev = parse_orders(_orders_prev, _fretes_prev, _reimb_prev,
                                            _shipinfo_prev, _custos_dev_prev)
                _aprov_prev  = _df_raw_prev[~_df_raw_prev["Cancelada"]] if not _df_raw_prev.empty else _df_raw_prev

            # Função auxiliar: agrega faturamento e unidades por semana (dias 1-7, 8-14, 15-21, 22-fim)
            def _agrega_semanas(df_aprov, ano, mes):
                _ult_dia = _cal_sw.monthrange(ano, mes)[1]
                _semanas = [
                    ("Semana 1", 1, 7),
                    ("Semana 2", 8, 14),
                    ("Semana 3", 15, 21),
                    ("Semana 4", 22, _ult_dia),
                ]
                _out = []
                for _label, _di, _df_dia in _semanas:
                    if df_aprov.empty:
                        _out.append({"label": _label, "di": _di, "df": _df_dia, "fat": 0.0, "qtd": 0})
                        continue
                    _df_s = df_aprov[
                        (df_aprov["Data"].dt.year == ano) &
                        (df_aprov["Data"].dt.month == mes) &
                        (df_aprov["Data"].dt.day >= _di) &
                        (df_aprov["Data"].dt.day <= _df_dia)
                    ]
                    _fat = float(_df_s["Receita Bruta"].sum())
                    _qtd = int(_df_s["Quantidade"].sum()) if "Quantidade" in _df_s.columns else len(_df_s)
                    _out.append({"label": _label, "di": _di, "df": _df_dia, "fat": _fat, "qtd": _qtd})
                return _out

            _semanas_atual = _agrega_semanas(aprovadas, _ano_ref, _mes_num_ref)
            _semanas_prev  = _agrega_semanas(_aprov_prev, _ano_prev, _mes_prev)

            # Detecta se o mês de referência é o mês corrente (para marcar semana em curso)
            import zoneinfo as _zi_sw
            _tz_sw = _zi_sw.ZoneInfo("America/Sao_Paulo")
            _hoje_sw = pd.Timestamp.now(_tz_sw).date()
            _mes_ref_completo = (_hoje_sw.year, _hoje_sw.month) != (_ano_ref, _mes_num_ref)

            _meses_pt_sw = ["","jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
            _rot_atual = f"{_meses_pt_sw[_mes_num_ref]}/{str(_ano_ref)[2:]}"
            _rot_prev  = f"{_meses_pt_sw[_mes_prev]}/{str(_ano_prev)[2:]}"

            # Monta os 4 cards
            _cards_html = ""
            for _s_at, _s_pr in zip(_semanas_atual, _semanas_prev):
                _di, _df_dia = _s_at["di"], _s_at["df"]
                _fat_at, _fat_pr = _s_at["fat"], _s_pr["fat"]
                _qtd_at, _qtd_pr = _s_at["qtd"], _s_pr["qtd"]

                _parcial = (not _mes_ref_completo) and (_di <= _hoje_sw.day <= _df_dia) and (_hoje_sw.month == _mes_num_ref)
                _futura  = (not _mes_ref_completo) and (_hoje_sw.day < _di) and (_hoje_sw.month == _mes_num_ref)

                if _fat_pr > 0 and not _parcial and not _futura:
                    _delta_fat = (_fat_at - _fat_pr) / _fat_pr * 100
                else:
                    _delta_fat = None
                if _qtd_pr > 0 and not _parcial and not _futura:
                    _delta_qtd = (_qtd_at - _qtd_pr) / _qtd_pr * 100
                else:
                    _delta_qtd = None

                if _parcial:
                    _border_c = "#FCD34D"; _bg_c = "#FFFBEB"
                    _badge_bg = "#F59E0B"; _badge_txt = "parcial"
                elif _futura:
                    _border_c = "#E2E8F0"; _bg_c = "#F8FAFC"
                    _badge_bg = "#94A3B8"; _badge_txt = "próxima"
                elif _delta_fat is None:
                    _border_c = "#E2E8F0"; _bg_c = "#F8FAFC"
                    _badge_bg = "#94A3B8"; _badge_txt = "sem dados"
                elif _delta_fat >= 0:
                    _border_c = "#86EFAC"; _bg_c = "#F0FDF4"
                    _badge_bg = "#16A34A"; _badge_txt = ("▲ %.1f%%" % _delta_fat).replace(".",",")
                else:
                    _border_c = "#FCA5A5"; _bg_c = "#FEF2F2"
                    _badge_bg = "#DC2626"; _badge_txt = ("▼ %.1f%%" % abs(_delta_fat)).replace(".",",")

                _max_fat = max(_fat_at, _fat_pr, 1)
                _flex_at = _fat_at / _max_fat if _max_fat > 0 else 0
                _flex_pr = _fat_pr / _max_fat if _max_fat > 0 else 0

                if _delta_qtd is None:
                    _delta_qtd_html = ""
                elif _delta_qtd >= 0:
                    _delta_qtd_html = " · <span style='color:#16A34A;'>" + ("▲ %.1f%%" % _delta_qtd).replace(".",",") + "</span>"
                else:
                    _delta_qtd_html = " · <span style='color:#DC2626;'>" + ("▼ %.1f%%" % abs(_delta_qtd)).replace(".",",") + "</span>"

                _cards_html += (
                    f"<div style='border:1px solid {_border_c};background:{_bg_c};border-radius:12px;padding:14px 14px 12px;'>"
                    f"<div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;'>"
                    f"<div><div style='font-size:13px;font-weight:800;color:#0F172A;'>{_s_at['label']}</div>"
                    f"<div style='font-size:10px;color:#64748B;margin-top:1px;'>{_di:02d}–{_df_dia:02d} {_meses_pt_sw[_mes_num_ref]}</div></div>"
                    f"<div style='background:{_badge_bg};color:white;font-size:10px;font-weight:700;padding:3px 8px;border-radius:99px;white-space:nowrap;'>{_badge_txt}</div>"
                    f"</div>"
                    f"<div style='margin-bottom:10px;'>"
                    f"<div style='font-size:10px;color:#64748B;text-transform:uppercase;letter-spacing:.3px;margin-bottom:3px;'>Faturamento</div>"
                    f"<div style='font-size:16px;font-weight:800;color:#0F172A;'>R$ {_fat_at:,.0f}</div>"
                    f"<div style='display:flex;gap:2px;height:4px;margin-top:6px;'>"
                    f"<div style='flex:{_flex_at:.3f};background:#7C3AED;border-radius:2px;min-width:2px;'></div>"
                    f"<div style='flex:{_flex_pr:.3f};background:#CBD5E1;border-radius:2px;min-width:2px;'></div>"
                    f"</div>"
                    f"<div style='font-size:10px;color:#94A3B8;margin-top:3px;'>vs R$ {_fat_pr:,.0f}</div>"
                    f"</div>"
                    f"<div>"
                    f"<div style='font-size:10px;color:#64748B;text-transform:uppercase;letter-spacing:.3px;margin-bottom:3px;'>Unidades</div>"
                    f"<div style='font-size:16px;font-weight:800;color:#0F172A;'>{_qtd_at}</div>"
                    f"<div style='font-size:10px;color:#94A3B8;margin-top:2px;'>vs {_qtd_pr}{_delta_qtd_html}</div>"
                    f"</div>"
                    f"</div>"
                )

            _fat_tot_at = sum(s["fat"] for s in _semanas_atual)
            _fat_tot_pr = sum(s["fat"] for s in _semanas_prev)
            _qtd_tot_at = sum(s["qtd"] for s in _semanas_atual)
            _qtd_tot_pr = sum(s["qtd"] for s in _semanas_prev)
            _d_fat_tot = ((_fat_tot_at - _fat_tot_pr) / _fat_tot_pr * 100) if _fat_tot_pr > 0 else None
            _d_qtd_tot = ((_qtd_tot_at - _qtd_tot_pr) / _qtd_tot_pr * 100) if _qtd_tot_pr > 0 else None

            def _fmt_delta(d):
                if d is None:
                    return "<span style='color:#94A3B8;'>—</span>"
                if d >= 0:
                    return "<span style='color:#16A34A; font-weight:700;'>" + ("▲ %.1f%%" % d).replace(".",",") + "</span>"
                return "<span style='color:#DC2626; font-weight:700;'>" + ("▼ %.1f%%" % abs(d)).replace(".",",") + "</span>"

            st.markdown(
                "<div style='background:white;border:0.5px solid #E2E8F0;border-radius:12px;padding:20px 22px;'>"
                "<div style='display:flex;justify-content:space-between;align-items:baseline;margin-bottom:20px;'>"
                "<div>"
                "<div style='font-size:15px;font-weight:800;color:#0F172A;'>Comparativo semanal</div>"
                f"<div style='font-size:12px;color:#64748B;margin-top:2px;'>{_rot_atual} <span style='color:#CBD5E1;'>·</span> vs mesma semana de {_rot_prev}</div>"
                "</div>"
                "<div style='display:flex;gap:16px;font-size:11px;color:#64748B;'>"
                "<span style='display:flex;align-items:center;gap:4px;'><span style='width:8px;height:8px;border-radius:2px;background:#7C3AED;'></span>atual</span>"
                "<span style='display:flex;align-items:center;gap:4px;'><span style='width:8px;height:8px;border-radius:2px;background:#CBD5E1;'></span>anterior</span>"
                "</div>"
                "</div>"
                "<div style='display:grid;grid-template-columns:repeat(4,1fr);gap:12px;'>"
                f"{_cards_html}"
                "</div>"
                "<div style='margin-top:14px;background:#F8FAFC;border-radius:10px;padding:14px 16px;display:grid;grid-template-columns:1fr 1fr 1fr;gap:16px;align-items:center;'>"
                "<div>"
                "<div style='font-size:11px;color:#64748B;text-transform:uppercase;letter-spacing:.3px;'>Total do mês</div>"
                f"<div style='font-size:11px;color:#94A3B8;margin-top:1px;'>{_rot_atual}</div>"
                "</div>"
                "<div>"
                f"<div style='font-size:16px;font-weight:800;color:#0F172A;'>R$ {_fat_tot_at:,.0f}</div>"
                f"<div style='font-size:10px;color:#94A3B8;'>vs R$ {_fat_tot_pr:,.0f} · {_fmt_delta(_d_fat_tot)}</div>"
                "</div>"
                "<div>"
                f"<div style='font-size:16px;font-weight:800;color:#0F172A;'>{_qtd_tot_at} unid.</div>"
                f"<div style='font-size:10px;color:#94A3B8;'>vs {_qtd_tot_pr} · {_fmt_delta(_d_qtd_tot)}</div>"
                "</div>"
                "</div>"
                "</div>",
                unsafe_allow_html=True
            )

            st.markdown("<br>", unsafe_allow_html=True)
        # ─── FIM QUADRO COMPARATIVO SEMANAL ───

        # GRÁFICO LUCRO POR DIA — gradiente verde + label de média
        st.markdown('<div class="card">', unsafe_allow_html=True)
        st.markdown('<div class="small-title">Lucro real por dia (R$)</div><br>', unsafe_allow_html=True)
        if len(daily_agg) > 1:
            # Adiciona margem média ao daily_agg para tooltip
            daily_agg["Margem"] = (daily_agg["Lucro"] / daily_agg["Receita"].replace(0,1) * 100).round(1)
            area_lucro = alt.Chart(daily_agg).mark_area(
                interpolate="monotone",
                color=alt.Gradient(gradient="linear",
                    stops=[alt.GradientStop(color="#16A34A44",offset=0),
                           alt.GradientStop(color="#16A34A00",offset=1)],
                    x1=1,x2=1,y1=1,y2=0)
            ).encode(x=alt.X("Dia:T",title=None), y=alt.Y("Lucro:Q",title=None))

            linha_lucro = alt.Chart(daily_agg).mark_line(
                interpolate="monotone", color="#16A34A", strokeWidth=3
            ).encode(x="Dia:T", y="Lucro:Q")

            pontos_lucro = alt.Chart(daily_agg).mark_point(filled=True, size=80).encode(
                x=alt.X("Dia:T",title=None), y=alt.Y("Lucro:Q",title=None),
                color=alt.Color("Cor:N", scale=alt.Scale(domain=["Acima","Abaixo"],
                                range=["#16A34A","#EF4444"]),
                                legend=alt.Legend(title="vs Média",
                                    labelExpr="datum.label === 'Acima' ? '▲ Acima' : '▼ Abaixo'",
                                    orient="top-right")),
                tooltip=[alt.Tooltip("Dia:T",title="Data",format="%d/%m/%Y"),
                         alt.Tooltip("Lucro:Q",title="Lucro R$",format=",.2f"),
                         alt.Tooltip("Receita:Q",title="Receita R$",format=",.2f"),
                         alt.Tooltip("Quantidade:Q",title="Qtd vendida",format=",.0f"),
                         alt.Tooltip("Margem:Q",title="Margem média %",format=".1f")])

            media_rule = alt.Chart(pd.DataFrame({"media":[media_lucro]})).mark_rule(
                color="#94A3B8", strokeDash=[6,4], strokeWidth=1.5
            ).encode(y=alt.Y("media:Q"),
                     tooltip=[alt.Tooltip("media:Q",title="Média do período R$",format=",.2f")])

            media_text = alt.Chart(pd.DataFrame({
                "media":[media_lucro], "Dia":[daily_agg["Dia"].max()]
            })).mark_text(align="right", dy=-8, fontSize=11, fontWeight=700, color="#64748B").encode(
                x=alt.X("Dia:T"), y=alt.Y("media:Q"),
                text=alt.value(f"Média: R$ {media_lucro:,.0f}")
            )

            st.altair_chart(
                (area_lucro + linha_lucro + pontos_lucro + media_rule + media_text).properties(height=300),
                use_container_width=True
            )
        else:
            st.info("Gráfico disponível com 2+ dias de dados.")
        st.markdown('</div>', unsafe_allow_html=True)

        # MARGEM PONDERADA POR SKU
        st.markdown('<div class="card">', unsafe_allow_html=True)
        st.markdown('<div class="small-title">Margem ponderada por SKU</div>', unsafe_allow_html=True)
        st.markdown(f'<div class="muted">Faturamento, participação e margem ponderada — {label_periodo}</div><br>', unsafe_allow_html=True)

        pond = aprovadas.copy()
        sku_pond = pond.groupby("SKU").agg(
            Vendas=("Venda","count"),
            Unidades=("Quantidade","sum"),
            Receita=("Receita Bruta","sum"),
            Lucro=("Lucro","sum"),
        ).reset_index()
        sku_pond["Margem %"]      = (sku_pond["Lucro"] / sku_pond["Receita"].replace(0,1) * 100).round(2)
        sku_pond["Participação %"]= (sku_pond["Receita"] / sku_pond["Receita"].sum() * 100).round(1)
        sku_pond = sku_pond.sort_values("Receita", ascending=False).reset_index(drop=True)

        for _, sr in sku_pond.iterrows():
            cor_m = "#16A34A" if sr["Margem %"] >= 15 else "#B45309" if sr["Margem %"] >= 8 else "#DC2626"
            bar_w = min(int(sr["Participação %"] * 3), 100)
            st.markdown(f"""
        <div style="display:flex;align-items:center;gap:16px;padding:12px 0;border-bottom:1px solid #F1F5F9;">
            <div style="min-width:70px;font-weight:900;color:#7C3AED;font-size:15px;">{sr['SKU']}</div>
            <div style="flex:1;">
                <div style="display:flex;justify-content:space-between;margin-bottom:4px;">
                    <span style="font-weight:700;color:#0F172A;">R$ {sr['Receita']:,.2f}</span>
                    <span style="color:#64748B;font-size:13px;">{sr['Participação %']:.1f}% do faturamento</span>
                </div>
                <div style="background:#F1F5F9;border-radius:999px;height:6px;">
                    <div style="background:#7C3AED;width:{bar_w}%;height:6px;border-radius:999px;"></div>
                </div>
            </div>
            <div style="min-width:80px;text-align:center;">
                <div style="font-size:12px;color:#64748B;font-weight:600;">Vendas / Unid</div>
                <div style="font-weight:800;color:#0F172A;">{int(sr['Vendas'])} / {int(sr['Unidades'])}</div>
            </div>
            <div style="min-width:90px;text-align:right;">
                <div style="font-size:12px;color:#64748B;font-weight:600;">Lucro</div>
                <div style="font-weight:800;color:{cor_m};">R$ {sr['Lucro']:,.2f}</div>
            </div>
            <div style="min-width:70px;text-align:right;">
                <span style="background:{'#DCFCE7' if sr['Margem %']>=15 else '#FEF9C3' if sr['Margem %']>=8 else '#FEE2E2'};
                             color:{cor_m};border-radius:999px;padding:4px 12px;font-size:14px;font-weight:900;">
                    {sr['Margem %']:.2f}%
                </span>
            </div>
        </div>""", unsafe_allow_html=True)
        st.markdown('</div>', unsafe_allow_html=True)

        # TABELA DE PEDIDOS DETALHADOS — dentro de expander
        st.markdown('<div class="card">', unsafe_allow_html=True)

        fat_total = aprovadas["Receita Bruta"].sum() or 1

        def badge(valor, total, bg, txt):
            pct = abs(valor/total*100) if total else 0
            return (f'<span style="font-weight:700;">R$ {valor:,.2f}</span> '
                    f'<span style="background:{bg};color:{txt};border-radius:999px;'
                    f'padding:2px 7px;font-size:11px;font-weight:800;">{pct:.0f}%</span>')

        def margem_badge(pct, lucro=None):
            bg  = "#DCFCE7" if pct>=15 else "#FEF9C3" if pct>=8 else "#FEE2E2"
            txt = "#15803D" if pct>=15 else "#854D0E" if pct>=8 else "#DC2626"
            lucro_str = f'<span style="font-weight:700;color:{txt};">R$ {lucro:,.2f}</span> ' if lucro is not None else ""
            return (f'{lucro_str}'
                    f'<span style="background:{bg};color:{txt};border-radius:999px;'
                    f'padding:2px 9px;font-size:12px;font-weight:800;">{pct:.1f}%</span>')

        def status_icon(s):
            return {"paid":"🚚","cancelled":"❌"}.get(s,"⏳")

        corr_map = {r: v for r, v in load_correcoes(str(user_id)).items()}

        linhas_detalhadas = []
        linhas = ""
        for _, row in df.iterrows():
            cancelada = row["Cancelada"]
            devolvida = row.get("Categoria") == "devolvida"
            status_frete_reverso = row.get("Situação frete reverso", "")
            frete_reverso_original = float(row.get("Frete reverso original", 0) or 0)
            if status_frete_reverso == "reembolsado":
                frete_reverso_html = (f'<span style="color:#2563EB;font-weight:800;">'
                                      f'Reembolsado · R$ {frete_reverso_original:,.2f}</span>')
            elif status_frete_reverso == "cobrado":
                frete_reverso_html = (f'<span style="color:#DC2626;font-weight:800;">'
                                      f'Reverso · R$ {float(row["Frete"]):,.2f}</span>')
            elif status_frete_reverso == "gratis":
                frete_reverso_html = '<span style="color:#16A34A;font-weight:800;">Grátis · R$ 0,00</span>'
            else:
                frete_reverso_html = '<span style="color:#B45309;font-weight:800;">Custo não confirmado</span>'
            bg_row    = "#FFF5F5" if cancelada else "white"
            rec       = row["Receita Bruta"]
            corrigido = row.get("Corrigido", False)
            fifo_flag = row.get("FIFO", False)

            tag_custo = ""
            if corrigido:
                tag_custo = '<span style="background:#FEF3C7;color:#92400E;border-radius:4px;padding:1px 5px;font-size:10px;font-weight:700;">CORRIGIDO</span> '
            elif fifo_flag:
                tag_custo = '<span style="background:#EDE9FE;color:#5B21B6;border-radius:4px;padding:1px 5px;font-size:10px;font-weight:700;">FIFO</span> '

            linha_html = f"""<tr style="background:{bg_row};border-bottom:1px solid #F1F5F9;">
            <td style="padding:10px 8px;font-weight:800;color:#7C3AED;white-space:nowrap;">{row['SKU']}</td>
            <td style="padding:10px 8px;color:#64748B;font-size:13px;white-space:nowrap;">{pd.to_datetime(row['Data']).strftime('%d/%m/%Y %H:%M')}</td>
            <td style="padding:10px 8px;font-size:18px;text-align:center;">{status_icon(row['Status'])}</td>
            <td style="padding:10px 8px;text-align:center;font-weight:700;">{int(row['Quantidade'])}</td>
            <td style="padding:10px 8px;font-weight:700;">{badge(rec, fat_total,'#DCFCE7','#15803D')}</td>
            <td style="padding:10px 8px;">{frete_reverso_html if devolvida else ('–' if cancelada else badge(row['Frete'], rec,'#DBEAFE','#1D4ED8'))}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else badge(row['Taxas ML'], rec,'#FEF3C7','#B45309')}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else f'{tag_custo}{badge(row["Custo Total"], rec, "#EDE9FE","#6D28D9")}'}</td>
            <td style="padding:10px 8px;">{'–' if cancelada else badge(row['Imposto'], rec,'#F1F5F9','#475569')}</td>
            <td style="padding:10px 8px;text-align:center;">{('<span style="color:#B45309;font-weight:700;">Devolvida</span>' if devolvida else '<span style="color:#DC2626;font-weight:700;">Cancelada</span>') if cancelada else margem_badge(row.get('Margem %',0), row.get('Lucro',0))}</td>
            <td style="padding:10px 8px;color:#94A3B8;font-size:12px;white-space:nowrap;">{row['Venda']}</td>
        </tr>"""

            linhas_detalhadas.append(linha_html)

        tabela_html = f"""<div style="overflow-x:auto;">
    <table style="width:100%;border-collapse:collapse;font-family:'Inter',sans-serif;font-size:13px;">
        <thead><tr style="background:#F8FAFC;border-bottom:2px solid #E2E8F0;">
            <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">SKU</th>
            <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Data</th>
            <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Transp.</th>
            <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Qnt.</th>
            <th style="padding:10px 8px;text-align:left;color:#16A34A;font-size:11px;font-weight:800;text-transform:uppercase;">Receita (=)</th>
            <th style="padding:10px 8px;text-align:left;color:#1D4ED8;font-size:11px;font-weight:800;text-transform:uppercase;">Frete (-)</th>
            <th style="padding:10px 8px;text-align:left;color:#B45309;font-size:11px;font-weight:800;text-transform:uppercase;">Tarifa (-)</th>
            <th style="padding:10px 8px;text-align:left;color:#6D28D9;font-size:11px;font-weight:800;text-transform:uppercase;">Custo (-)</th>
            <th style="padding:10px 8px;text-align:left;color:#475569;font-size:11px;font-weight:800;text-transform:uppercase;">Imposto (-)</th>
            <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">M. de Contrib. (=)</th>
            <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">N.º Venda</th>
        </tr></thead>
        <tbody>{linhas}</tbody>
    </table></div>"""

        with st.expander(f"🧾 Ver vendas detalhadas ({len(df)} pedidos)", expanded=False):
            st.caption("Filtre por SKU ou pelas demais colunas. Os filtros são combinados e aceitam parte do texto, sem diferenciar maiúsculas de minúsculas.")
            nomes_filtros = ["SKU", "Data", "Transp.", "Qnt.", "Receita (=)",
                             "Frete (-)", "Tarifa (-)", "Custo (-)", "Imposto (-)",
                             "M. de Contrib. (=)", "N.º Venda"]
            def limpar_filtros_vendas():
                for indice in range(len(nomes_filtros)):
                    st.session_state[f"vendas_detalhadas_filtro_{indice}"] = ""

            st.button("Limpar filtros", key="limpar_filtros_vendas",
                      on_click=limpar_filtros_vendas)
            filtros_detalhados = []
            for inicio in range(0, len(nomes_filtros), 4):
                campos = st.columns(4)
                for deslocamento, nome in enumerate(nomes_filtros[inicio:inicio + 4]):
                    indice = inicio + deslocamento
                    with campos[deslocamento]:
                        filtros_detalhados.append(st.text_input(
                            nome, key=f"vendas_detalhadas_filtro_{indice}",
                            placeholder="Digite para filtrar"))

            linhas_filtradas = []
            for linha_detalhada in linhas_detalhadas:
                celulas = re.findall(r"<td\b[^>]*>(.*?)</td>", linha_detalhada, flags=re.S)
                textos = [unescape(re.sub(r"<[^>]+>", " ", celula)) for celula in celulas]
                # Permite buscar o transporte também por palavras, além dos ícones.
                if len(textos) > 2:
                    textos[2] += {"🚚": " pago paid transporte envio",
                                   "❌": " cancelado cancelled",
                                   "⏳": " pendente aguardando"}.get(textos[2].strip(), "")
                if len(textos) == len(filtros_detalhados) and all(
                    " ".join(filtro.split()).casefold() in " ".join(texto.split()).casefold()
                    for filtro, texto in zip(filtros_detalhados, textos)
                ):
                    linhas_filtradas.append(linha_detalhada)
            st.caption(f"Exibindo {len(linhas_filtradas)} de {len(df)} pedidos")
            if linhas_filtradas:
                tabela_filtrada = tabela_html.replace(
                    "<tbody></tbody>", "<tbody>" + "".join(linhas_filtradas) + "</tbody>")
                st.markdown(tabela_filtrada, unsafe_allow_html=True)
            else:
                st.info("Nenhuma venda encontrada com os filtros informados.")
            # CORREÇÕES MANUAIS dentro do mesmo expander
            st.markdown("<br>", unsafe_allow_html=True)
            with st.expander("✏️ Corrigir custo de vendas manualmente"):
                vendas_opts = {f"{row['Venda']} — {row['SKU']} {pd.to_datetime(row['Data']).strftime('%d/%m %H:%M')} R${row['Receita Bruta']:.2f}": str(row['Venda'])
                               for _, row in df[~df["Cancelada"]].iterrows()}
                venda_sel    = st.selectbox("Selecione a venda", list(vendas_opts.keys()), key="corr_venda")
                venda_id_sel = vendas_opts[venda_sel]
                row_sel      = df[df["Venda"] == venda_id_sel].iloc[0]
                custo_atual  = corr_map.get(venda_id_sel, {}).get("custo_unitario", row_sel["Custo Unitário"])
                cc1, cc2 = st.columns(2)
                with cc1:
                    novo_custo = st.number_input("Custo unitário correto (R$)", value=float(custo_atual), step=0.01, format="%.4f", key="corr_custo")
                with cc2:
                    motivo = st.text_input("Motivo (opcional)", key="corr_motivo")
                bc1, bc2 = st.columns(2)
                with bc1:
                    if st.button("💾 Salvar correção", type="primary", use_container_width=True):
                        save_correcao(str(user_id), venda_id_sel, novo_custo, motivo)
                        st.success(f"Custo da venda {venda_id_sel} corrigido para R$ {novo_custo:.4f}")
                        st.cache_data.clear()
                        st.rerun()
                with bc2:
                    if venda_id_sel in corr_map:
                        if st.button("🗑️ Remover correção", use_container_width=True):
                            delete_correcao(str(user_id), venda_id_sel)
                            st.success("Correção removida.")
                            st.cache_data.clear()
                            st.rerun()

        st.markdown('</div>', unsafe_allow_html=True)


        # ═══════════════════════════════════════════════════════════════
        # PAINEL DE SAÚDE DA CONTA
        # ═══════════════════════════════════════════════════════════════
        st.markdown("### 🏥 Saúde da Conta")
        if _sensor_erro:
            st.warning(f"⚠️ {_sensor_erro}")

        if _diag is not None:
            _mk, _snap, _mud, _info = _diag
            _exp = _mk.get("seller_experience")

            # Alerta do Programa Decola: enquanto NEWBIE, exposição é protegida.
            if str(_exp).upper() == "NEWBIE":
                st.info("🛡️ **Programa Decola ativo.** Enquanto sua experiência for NEWBIE, seus anúncios "
                        "não perdem exposição por notas baixas. O momento crítico é quando você **sair do NEWBIE** — "
                        "aí as notas de experiência passam a valer exposição de verdade. Vigie essa mudança.")

            # ── Linha 1: velocímetros de estágio (régua ordinal real) ──
            col1, col2, col3 = st.columns(3)
            with col1:
                st.markdown(_svg_estagios("Experiência da conta",
                            ["Newbie", "Intermediate", "Advanced"], _exp,
                            mudou=("seller_experience" in _mud)), unsafe_allow_html=True)
            with col2:
                _cor = (_mk.get("level_id") or "").replace("_", " ").title() or "—"
                st.markdown(_svg_estagios("Reputação (cor)",
                            ["1 Red", "2 Orange", "3 Yellow", "4 L.Green", "5 Green"],
                            _mapa_cor(_mk.get("level_id")), mudou=False), unsafe_allow_html=True)
            with col3:
                st.markdown(_svg_estagios("MercadoLíder",
                            ["—", "Silver", "Gold", "Platinum"],
                            (_mk.get("power_seller_status") or "—").title(), mudou=False),
                            unsafe_allow_html=True)

            # ── Linha 2: métricas com zona de perigo (o fôlego que você tem) ──
            st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)
            st.caption("Métricas de qualidade — ponteiro na zona verde = saudável. "
                       "⚠️ Tetos são configuráveis (confirme os limites oficiais no seu Seller Central).")
            m1, m2, m3 = st.columns(3)
            # tetos conservadores (fração). Ajustáveis quando confirmar os oficiais.
            with m1:
                st.markdown(_svg_gauge_meta("Reclamações", _mk.get("claims_rate"), 0.02, 0.07),
                            unsafe_allow_html=True)
            with m2:
                st.markdown(_svg_gauge_meta("Atraso no envio", _mk.get("delayed_rate"), 0.15, 0.25),
                            unsafe_allow_html=True)
            with m3:
                st.markdown(_svg_gauge_meta("Cancelamentos", _mk.get("cancel_rate"), 0.01, 0.03),
                            unsafe_allow_html=True)

            # ── Linha 3: cartões informativos (sem régua honesta) ──
            st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)
            i1, i2, i3, i4 = st.columns(4)
            i1.metric("Crédito (rank)", (_mk.get("credit_rank") or "—").title())
            i2.metric("Faixa de crédito", _mk.get("credit_level_id") or "—")
            i3.metric("Transações", f"{_mk.get('transactions_total') or 0:,}".replace(",", "."))
            _neg = ((_info.get("seller_reputation", {}) or {}).get("transactions", {}) or {}).get("ratings", {}) or {}
            i4.metric("Avaliações negativas", _neg.get("negative", "—"))

            # ── Mudanças detectadas (histórico) ──
            if _mud:
                _linhas = " · ".join(f"{k}: {v['de']}→{v['para']} ({v['quando']})" for k, v in _mud.items())
                st.success(f"📈 Mudanças desde o último registro: {_linhas}")
            elif _hist_erro:
                st.caption("ℹ️ Detecção de mudança inativa — crie a tabela `sensores_conta` no Supabase para ligar o histórico.")

        # ── Saúde dos anúncios ATIVOS (validado: só ativos importam) ──
        _saude = get_saude_anuncios(str(user_id), token) if token else {}
        if _saude and not _saude.get("erro"):
            _ua = _saude.get("unhealthy_ativos"); _wa = _saude.get("warning_ativos")
            st.markdown("<div style='height:6px'></div>", unsafe_allow_html=True)
            s1, s2 = st.columns(2)
            _cor_u = "#DC2626" if (_ua or 0) > 0 else "#16A34A"
            s1.markdown(f"""<div style="background:#fff;border:1px solid #EEE;border-radius:14px;padding:12px 16px;">
<div style="font-size:11px;font-weight:800;color:#6B7280;">🔴 Anúncios ATIVOS perdendo exposição</div>
<div style="font-size:26px;font-weight:900;color:{_cor_u};">{_ua if _ua is not None else '—'}</div></div>""",
                        unsafe_allow_html=True)
            s2.markdown(f"""<div style="background:#fff;border:1px solid #EEE;border-radius:14px;padding:12px 16px;">
<div style="font-size:11px;font-weight:800;color:#6B7280;">⚠️ Anúncios ATIVOS em risco</div>
<div style="font-size:26px;font-weight:900;color:#D97706;">{_wa if _wa is not None else '—'}</div></div>""",
                        unsafe_allow_html=True)
            if _saude.get("ids_unhealthy_ativos"):
                st.caption("Perdendo exposição (revise no Seller Central → Experiência de compra): "
                           + ", ".join(_saude["ids_unhealthy_ativos"][:10]))

        # ── Experiência de compra por anúncio: reclamações a cada X vendas ──
        st.markdown("<div style='height:14px'></div>", unsafe_allow_html=True)
        st.markdown("#### 🎯 Experiência de Compra por Anúncio (últimos 60 dias)")
        st.caption("Reclamações abertas no período cruzadas com os pedidos de cada anúncio — mesma janela de "
                   "60 dias que o próprio Mercado Livre usa pro claims_rate da conta. Anúncios com menos de "
                   "15 vendas no período mostram só a contagem bruta: amostra pequena demais pra virar %.")

        _d60_from = (agora_br - timedelta(days=60)).strftime("%Y-%m-%dT00:00:00.000-03:00")
        _d60_to   = agora_br.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")

        with st.spinner("Calculando experiência de compra por anúncio..."):
            _orders_60 = get_orders(str(user_id), token, _d60_from, _d60_to)
            # Só consulta reclamação de pedidos aprovados — cancelado não entra no
            # denominador de vendas mesmo, então nem vale gastar chamada com ele.
            _order_ids_60 = tuple(sorted({str(o.get("id")) for o in _orders_60
                                           if o.get("id") and o.get("status") != "cancelled"}))
            _token_hash_claims = token[-8:] if token else ""
            _claims_por_pedido, _erro_claims, _n_falhas_claims = get_claims_por_pedidos(_order_ids_60, _token_hash_claims, token)

        if not _orders_60:
            st.info("Sem vendas nos últimos 60 dias pra calcular a experiência de compra por anúncio.")
        elif _n_falhas_claims and not _claims_por_pedido:
            st.warning(f"⚠️ Não consegui buscar as reclamações (claims) agora — {_n_falhas_claims} de "
                       f"{len(_order_ids_60)} pedido(s) falharam mesmo após 3 tentativas.")
            with st.expander("Ver erro técnico (pra ajustarmos juntos)"):
                st.code(_erro_claims)
        else:
            _df_reclamacoes = montar_ranking_reclamacoes(_orders_60, _claims_por_pedido, min_vendas=15)
            if _n_falhas_claims:
                st.caption(f"⚠️ {_n_falhas_claims} de {len(_order_ids_60)} pedido(s) não puderam ser verificados "
                           f"(rate limit, mesmo após 3 tentativas) — os números abaixo podem estar levemente "
                           f"subestimados. Recarregue em alguns minutos pra tentar de novo com esses pedidos.")
            if _df_reclamacoes.empty:
                st.info("Nenhuma venda encontrada nos últimos 60 dias pra montar o ranking por anúncio.")
            else:
                def _badge_taxa(row):
                    if row["Amostra suficiente"] and row["Taxa (%)"] is not None:
                        taxa = row["Taxa (%)"]
                        bg, txt = ("#DCFCE7", "#15803D") if taxa <= 2 else ("#FEF9C3", "#854D0E") if taxa <= 7 else ("#FEE2E2", "#DC2626")
                        taxa_html = (f'<span style="background:{bg};color:{txt};border-radius:999px;'
                                     f'padding:2px 9px;font-size:12px;font-weight:800;">{taxa:.1f}%</span>')
                        vpr = row["Vendas por reclamação"]
                        vpr_html = f"1 a cada {vpr:.0f}" if vpr else "—"
                    else:
                        taxa_html = ('<span style="background:#F1F5F9;color:#64748B;border-radius:999px;'
                                     'padding:2px 9px;font-size:11px;font-weight:800;">amostra pequena</span>')
                        vpr_html = "—"
                    return taxa_html, vpr_html

                _linhas_html = ""
                for _, _row in _df_reclamacoes.iterrows():
                    _taxa_html, _vpr_html = _badge_taxa(_row)
                    _linhas_html += f"""<tr style="border-bottom:1px solid #F1F5F9;">
                    <td style="padding:10px 8px;font-weight:700;">{_row['Anúncio']}</td>
                    <td style="padding:10px 8px;color:#94A3B8;font-size:12px;white-space:nowrap;">{_row['SKU']}</td>
                    <td style="padding:10px 8px;text-align:center;">{_row['Vendas (pedidos)']}</td>
                    <td style="padding:10px 8px;text-align:center;font-weight:700;">{_row['Reclamações']}</td>
                    <td style="padding:10px 8px;text-align:center;">{_taxa_html}</td>
                    <td style="padding:10px 8px;text-align:center;color:#64748B;font-size:12px;">{_vpr_html}</td>
                    <td style="padding:10px 8px;color:#64748B;font-size:12px;">{_row['Motivo predominante']}</td>
                </tr>"""

                _tabela_reclamacoes_html = f"""<div style="overflow-x:auto;">
            <table style="width:100%;border-collapse:collapse;font-family:'Inter',sans-serif;font-size:13px;">
                <thead><tr style="background:#F8FAFC;border-bottom:2px solid #E2E8F0;">
                    <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Anúncio</th>
                    <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">SKU</th>
                    <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Vendas</th>
                    <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Reclamações</th>
                    <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Taxa</th>
                    <th style="padding:10px 8px;text-align:center;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Vendas / reclamação</th>
                    <th style="padding:10px 8px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Motivo predominante</th>
                </tr></thead>
                <tbody>{_linhas_html}</tbody>
            </table></div>"""
                st.markdown(_tabela_reclamacoes_html, unsafe_allow_html=True)

        st.markdown("---")
        # ═══════════════════════════════════════════════════════════════
        # FIM DO PAINEL DE SAÚDE DA CONTA
        # ═══════════════════════════════════════════════════════════════

    # ══════════════════════════════════════════
    # ABA: CADASTRO DE CUSTOS
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "custos":
        st.markdown("""<div class="hero">
        <h1 class="hero-title">Cadastro de Custos</h1>
        <div style="opacity:.85;font-size:15px;margin-top:8px;">Custos por SKU e vigência — FIFO ativo a partir de 20/05/2026</div>
    </div>""", unsafe_allow_html=True)

        custos_df = load_custos(str(user_id))

        st.markdown('<div class="card">', unsafe_allow_html=True)
        st.markdown("**➕ Novo lote / vigência**")
        with st.form("form_custo", clear_on_submit=True):
            fc1, fc2, fc3 = st.columns(3)
            with fc1:
                sku_novo     = st.text_input("SKU", placeholder="ex: S_001")
                produto_novo = st.text_input("Produto", placeholder="ex: Seladora Térmica")
            with fc2:
                vigencia_nova = st.date_input("Vigência (início)", value=None)
                custo_produto = st.number_input("Custo unitário (R$)", min_value=0.0, step=0.01, format="%.4f")
            with fc3:
                qtd_comprada = st.number_input("Qtd comprada", min_value=0, step=1)
                frete_forn   = st.number_input("Frete fornecedor (R$)", min_value=0.0, step=0.01, format="%.2f")
            fc4, fc5, fc6 = st.columns(3)
            with fc4:
                embalagem   = st.number_input("Embalagem (R$)", min_value=0.0, step=0.01, format="%.2f")
            with fc5:
                outros      = st.number_input("Outros custos (R$)", min_value=0.0, step=0.01, format="%.2f")
            with fc6:
                margem_alvo = st.number_input("Margem alvo (%)", min_value=0.0, step=0.1, format="%.1f")
            obs = st.text_input("Observação", placeholder="opcional")
            if st.form_submit_button("💾 Salvar lote", type="primary", use_container_width=True):
                if not sku_novo:
                    st.error("SKU é obrigatório.")
                else:
                    qtd = int(qtd_comprada) if qtd_comprada > 0 else 1
                    save_custo(str(user_id), {
                        "sku": sku_novo.strip().upper(), "produto": produto_novo,
                        "vigencia": vigencia_nova.strftime("%Y-%m-%d") if vigencia_nova else None,
                        "qtd_comprada": int(qtd_comprada), "qtd_disponivel": int(qtd_comprada),
                        "custo_produto": round(custo_produto, 4),
                        "frete_fornecedor": round(frete_forn, 4),
                        "embalagem": round(embalagem, 4),
                        "outros_custos": round(outros, 4),
                        "margem_alvo": round(margem_alvo, 2),
                        "observacao": obs,
                    })
                    st.success(f"Lote {sku_novo} salvo!")
                    st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

        if not custos_df.empty:
            if "editing_lote" not in st.session_state:
                st.session_state["editing_lote"] = None

            # CSS da tabela de lotes
            st.markdown("""
        <style>
        .lote-id {
            font-size: 11px; font-weight: 700; color: #94A3B8;
            background: #F1F5F9; border-radius: 6px;
            padding: 3px 8px; display:inline-block;
        }
        .lote-sku {
            font-size: 11px; font-weight: 800; color: #7C3AED;
            background: #EDE9FE; border-radius: 6px;
            padding: 3px 8px; display:inline-block;
            white-space: nowrap;
        }
        .lote-produto { font-weight: 700; color: #0F172A; font-size:13px; }
        .lote-vig { font-size: 11.5px; color: #64748B; white-space:nowrap; }
        .lote-qtd { font-weight: 700; color: #0F172A; font-size:13px; }
        .lote-esgotado {
            font-size: 9px; font-weight: 800; letter-spacing:.8px;
            color: #DC2626; background: #FEE2E2;
            border-radius: 999px; padding: 3px 10px;
            white-space: nowrap; display:inline-block;
        }
        .lote-valor {
            font-family: 'Courier New',monospace; font-size: 11.5px;
            color: #334155; font-weight: 600; white-space:nowrap;
        }
        .lote-margem { font-weight: 800; color: #059669; font-size:13px; }
        .lote-margem-zero { font-weight: 700; color: #94A3B8; font-size:13px; }
        .lote-obs { font-size: 11px; color: #94A3B8; font-style: italic; }
        .lote-row-divider {
            height: 1px;
            background: linear-gradient(90deg, #E2E8F0 0%, #F8FAFC 60%, transparent 100%);
            margin: 0;
        }
        .lote-header-cell {
            font-size: 9.5px; font-weight: 800; letter-spacing: 1.2px;
            text-transform: uppercase; color: #94A3B8;
            padding: 6px 4px 8px 4px;
            border-bottom: 2px solid #E2E8F0;
        }
        .lote-cell {
            padding: 10px 4px;
            display: flex; align-items: center;
        }
        </style>
        """, unsafe_allow_html=True)

            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown("""
        <div style='display:flex;align-items:center;gap:10px;margin-bottom:16px;'>
          <span style='font-size:18px;'>📋</span>
          <span style='font-size:15px;font-weight:800;color:#0F172A;'>Lotes cadastrados</span>
          <span style='font-size:12px;color:#94A3B8;font-weight:500;margin-left:4px;'>Clique no ✏️ para editar uma linha</span>
        </div>
        """, unsafe_allow_html=True)

            COLS = [0.45, 0.7, 1.1, 0.75, 0.6, 0.85, 0.85, 0.85, 0.7, 0.65, 0.65, 1.0, 0.35]
            HDRS = ["ID","SKU","Produto","Vigência","Qtd Comp.","Qtd Disp.","Custo Unit.","Frete Forn.","Embalagem","Outros","Margem","Obs.",""]

            # Cabeçalho estilizado
            hrow = st.columns(COLS)
            for col, lbl in zip(hrow, HDRS):
                col.markdown(f"<div class='lote-header-cell'>{lbl}</div>", unsafe_allow_html=True)
            st.markdown("<div style='height:2px;background:linear-gradient(90deg,#7C3AED22,#E2E8F0,transparent);margin:0 0 4px 0;'></div>", unsafe_allow_html=True)

            for i, (_, lote) in enumerate(custos_df.iterrows()):
                lote_id  = int(lote["id"])
                is_edit  = st.session_state["editing_lote"] == lote_id
                vig_str  = lote["vigencia"].strftime("%d/%m/%Y") if pd.notna(lote["vigencia"]) else "–"
                qtd_d    = float(lote["qtd_disponivel"] or 0)
                esgotado = qtd_d < 0
                bg       = "#FFF7ED" if is_edit else ("#F8FAFC" if i % 2 == 0 else "#FFFFFF")
                border   = "border-left:3px solid #F59E0B;" if is_edit else "border-left:3px solid transparent;"

                row = st.columns(COLS)

                if not is_edit:
                    qtd_disp_html = f"<span class='lote-esgotado'>ESGOTADO</span>" if esgotado else f"<span class='lote-qtd'>{int(qtd_d)}</span>"
                    for col, html in zip(row, [
                        f"<div style='background:{bg};padding:8px 4px;{border}'><span class='lote-id'>#{lote_id}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-sku'>{lote['sku']}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-produto'>{lote['produto']}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-vig'>📅 {vig_str}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-qtd'>{int(lote['qtd_comprada'] or 0)}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'>{qtd_disp_html}</div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-valor'>R$ {float(lote['custo_produto']):.4f}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-valor'>R$ {float(lote['frete_fornecedor']):.4f}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-valor'>R$ {float(lote['embalagem']):.2f}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-valor'>R$ {float(lote['outros_custos']):.2f}</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='{"lote-margem" if float(lote['margem_alvo'])>0 else "lote-margem-zero"}'>{float(lote['margem_alvo']):.1f}%</span></div>",
                        f"<div style='background:{bg};padding:8px 4px;'><span class='lote-obs'>{str(lote['observacao'] or '')}</span></div>",
                    ]):
                        col.markdown(html, unsafe_allow_html=True)
                    if row[-1].button("✏️", key=f"edit_btn_{lote_id}", help="Editar linha"):
                        st.session_state["editing_lote"] = lote_id
                        st.rerun()
                else:
                    row[0].markdown(f"<div style='padding:8px 4px;{border}'><span class='lote-id'>#{lote_id}</span></div>", unsafe_allow_html=True)
                    e_sku    = row[1].text_input("",  value=str(lote["sku"]),     key=f"e_sku_{lote_id}",    label_visibility="collapsed")
                    e_prod   = row[2].text_input("",  value=str(lote["produto"]), key=f"e_prod_{lote_id}",   label_visibility="collapsed")
                    e_vig    = row[3].text_input("",  value=vig_str,              key=f"e_vig_{lote_id}",    label_visibility="collapsed", help="DD/MM/AAAA")
                    e_qtdc   = row[4].number_input("", value=int(lote["qtd_comprada"] or 0), min_value=0, step=1, key=f"e_qtdc_{lote_id}", label_visibility="collapsed")
                    e_qtdd   = row[5].number_input("", value=qtd_d, step=1.0, key=f"e_qtdd_{lote_id}", label_visibility="collapsed")
                    e_custo  = row[6].number_input("", value=float(lote["custo_produto"] or 0), min_value=0.0, step=0.01, format="%.4f", key=f"e_custo_{lote_id}", label_visibility="collapsed")
                    e_frete  = row[7].number_input("", value=float(lote["frete_fornecedor"] or 0), min_value=0.0, step=0.01, format="%.4f", key=f"e_frete_{lote_id}", label_visibility="collapsed")
                    e_embal  = row[8].number_input("", value=float(lote["embalagem"] or 0), min_value=0.0, step=0.01, format="%.2f", key=f"e_embal_{lote_id}", label_visibility="collapsed")
                    e_outros = row[9].number_input("", value=float(lote["outros_custos"] or 0), min_value=0.0, step=0.01, format="%.2f", key=f"e_outros_{lote_id}", label_visibility="collapsed")
                    e_margem = row[10].number_input("", value=float(lote["margem_alvo"] or 0), min_value=0.0, step=0.1, format="%.1f", key=f"e_margem_{lote_id}", label_visibility="collapsed")
                    e_obs    = row[11].text_input("", value=str(lote["observacao"] or ""), key=f"e_obs_{lote_id}", label_visibility="collapsed")

                    if row[-1].button("💾", key=f"save_btn_{lote_id}", help="Salvar"):
                        try:
                            from datetime import datetime as _dt
                            vig_parsed = _dt.strptime(e_vig, "%d/%m/%Y").strftime("%Y-%m-%d")
                        except Exception:
                            vig_parsed = lote["vigencia"].strftime("%Y-%m-%d") if pd.notna(lote["vigencia"]) else None
                        save_custo(str(user_id), {
                            "id": lote_id, "sku": e_sku, "produto": e_prod,
                            "vigencia": vig_parsed,
                            "qtd_comprada": int(e_qtdc), "qtd_disponivel": float(e_qtdd),
                            "custo_produto": round(float(e_custo), 4),
                            "frete_fornecedor": round(float(e_frete), 4),
                            "embalagem": round(float(e_embal), 4),
                            "outros_custos": round(float(e_outros), 4),
                            "margem_alvo": round(float(e_margem), 2),
                            "observacao": e_obs,
                        })
                        st.session_state["editing_lote"] = None
                        st.rerun()

                st.markdown("<div class='lote-row-divider'></div>", unsafe_allow_html=True)

            st.markdown('</div>', unsafe_allow_html=True)

    # ══════════════════════════════════════════
    # ABA: REGIME TRIBUTÁRIO
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "regime":
        st.markdown("""<div class="hero">
        <h1 class="hero-title">Regime Tributário</h1>
        <div style="opacity:.85;font-size:15px;margin-top:8px;">Alíquotas por período — aplicadas automaticamente por data de venda</div>
    </div>""", unsafe_allow_html=True)

        regime_df = load_regime(str(user_id))

        st.markdown('<div class="card">', unsafe_allow_html=True)
        st.markdown("**➕ Novo regime / alíquota**")
        with st.form("form_regime", clear_on_submit=True):
            rc1, rc2, rc3 = st.columns(3)
            with rc1:
                vig_reg  = st.date_input("Vigência (a partir de)", value=date.today())
            with rc2:
                regime   = st.selectbox("Regime", ["Simples Nacional","Lucro Presumido","Lucro Real","MEI","Isento"])
            with rc3:
                aliquota = st.number_input("Alíquota (%)", min_value=0.0, max_value=100.0, step=0.01, format="%.2f")
            if st.form_submit_button("💾 Salvar", type="primary", use_container_width=True):
                save_regime(str(user_id), {
                    "vigencia": vig_reg.strftime("%Y-%m-%d"),
                    "regime": regime,
                    "aliquota": aliquota,
                })
                st.success(f"{regime} {aliquota:.2f}% a partir de {vig_reg.strftime('%d/%m/%Y')}")
                st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

        if not regime_df.empty:
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown("**📋 Regimes cadastrados**")
            exibir = regime_df[["id","vigencia","regime","aliquota"]].copy()
            exibir["vigencia"]  = exibir["vigencia"].apply(lambda x: x.strftime("%d/%m/%Y") if pd.notna(x) else "–")
            exibir["aliquota"]  = exibir["aliquota"].apply(lambda x: f"{float(x):.2f}%")
            st.dataframe(exibir.rename(columns={"id":"ID","vigencia":"Vigência","regime":"Regime","aliquota":"Alíquota"}),
                         use_container_width=True, hide_index=True)
            st.markdown('</div>', unsafe_allow_html=True)

    # ══════════════════════════════════════════
    # ABA: CAIXA / CAPITAL
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "caixa":
        @st.fragment
        def render_caixa():
            from datetime import date, timedelta

            CATEGORIAS_INTER = [
                "Transferência do ML", "Fornecedor", "Frete / Logística",
                "Mercado Ads", "Embalagem", "Operacional",
                "Impostos / Taxas", "Pró-labore / Retirada", "Outros",
                "🚫 Ignorar (não conta no caixa)",
            ]
            CAT_IGNORAR = "🚫 Ignorar (não conta no caixa)"

            # ── Supabase helpers para extrato Inter ──
            def load_extrato(uid):
                sb = get_supabase()
                resp = sb.table("extrato_inter").select("*").eq("user_id", uid).order("data", desc=True).execute()
                if not resp.data:
                    return pd.DataFrame(columns=["id","data","valor","memo","categoria","conciliado","observacao"])
                df = pd.DataFrame(resp.data)
                df["data"]       = pd.to_datetime(df["data"], errors="coerce")
                df["valor"]      = pd.to_numeric(df["valor"], errors="coerce").fillna(0)
                df["conciliado"] = df["conciliado"].astype(bool)
                # Neutraliza transferências internas (porquinho/CDB): aplicação e resgate
                # não são entrada nem saída de caixa — o dinheiro só muda de "quadrado",
                # mas continua na mesma conta. Preserva rendimento (descrição diferente).
                if "memo" in df.columns:
                    _m = df["memo"].fillna("").str.strip().str.lower()
                    _transf = _m.str.startswith("aplicacao") | _m.str.startswith("aplicação") | _m.str.startswith("resgate")
                    df = df[~_transf].copy()
                return df

            def save_lancamento(uid, row):
                sb = get_supabase()
                sb.table("extrato_inter").upsert({"user_id": uid, **row}, on_conflict="user_id,id").execute()

            def update_lancamento(uid, lancamento_id, categoria, observacao, conciliado):
                sb = get_supabase()
                sb.table("extrato_inter").update({
                    "categoria": categoria,
                    "observacao": observacao,
                    "conciliado": conciliado,
                }).eq("user_id", uid).eq("id", lancamento_id).execute()

            def load_agendamentos_inter(uid):
                sb = get_supabase()
                resp = sb.table("agendamentos_inter").select("*").eq("user_id", uid).order("data").execute()
                if not resp.data:
                    return pd.DataFrame(columns=["id","data","valor","descricao","categoria","recorrente","pago"])
                df = pd.DataFrame(resp.data)
                df["data"]       = pd.to_datetime(df["data"], errors="coerce")
                df["valor"]      = pd.to_numeric(df["valor"], errors="coerce").fillna(0)
                df["pago"]       = df["pago"].astype(bool)
                df["recorrente"] = df["recorrente"].astype(bool)
                return df

            def save_agendamento(uid, row):
                sb = get_supabase()
                sb.table("agendamentos_inter").insert({"user_id": uid, **row}).execute()

            def editar_agendamento(uid, ag):
                """Abre o formulário da linha selecionada e atualiza o mesmo registro."""
                estado = f"editar_agendamento_{uid}"
                if str(st.session_state.get(estado, "")) != str(ag["id"]):
                    return
                chave = f"agendamento_{uid}_{ag['id']}"
                categorias = list(CATEGORIAS_INTER)
                categoria_atual = str(ag.get("categoria") or "")
                if categoria_atual not in categorias:
                    categorias.append(categoria_atual)
                with st.form(f"form_editar_{chave}"):
                    st.markdown("**Editar agendamento**")
                    e1, e2 = st.columns(2)
                    with e1:
                        nova_data = st.date_input("Data vencimento", value=pd.to_datetime(ag["data"]).date(), key=f"data_{chave}")
                        novo_valor = st.number_input("Valor (R$)", value=float(ag["valor"]), step=0.01, format="%.2f", key=f"valor_{chave}")
                        nova_recorrencia = st.checkbox("Recorrente (mensal)", value=bool(ag["recorrente"]), key=f"rec_{chave}")
                    with e2:
                        nova_descricao = st.text_input("Descrição", value=str(ag.get("descricao") or ""), key=f"desc_{chave}")
                        nova_categoria = st.selectbox("Categoria", categorias, index=categorias.index(categoria_atual), key=f"cat_{chave}")
                        novo_pago = st.checkbox("Pago", value=bool(ag["pago"]), key=f"pago_{chave}")
                    b1, b2 = st.columns(2)
                    salvar = b1.form_submit_button("💾 Salvar alterações", type="primary", use_container_width=True)
                    cancelar = b2.form_submit_button("Cancelar", use_container_width=True)
                if cancelar:
                    st.session_state.pop(estado, None)
                    st.rerun(scope="fragment")
                if salvar:
                    if novo_valor == 0 or not nova_descricao.strip():
                        st.error("Informe um valor diferente de zero e uma descrição.")
                    else:
                        try:
                            get_supabase().table("agendamentos_inter").update({
                                "data": nova_data.strftime("%Y-%m-%d"),
                                "valor": novo_valor,
                                "descricao": nova_descricao.strip(),
                                "categoria": nova_categoria,
                                "recorrente": nova_recorrencia,
                                "pago": novo_pago,
                            }).eq("user_id", uid).eq("id", str(ag["id"])).execute()
                        except Exception:
                            st.error("Não foi possível salvar. Suas alterações continuam no formulário; tente novamente.")
                        else:
                            st.session_state.pop(estado, None)
                            st.rerun(scope="fragment")

            def abrir_edicao_agendamento(uid, ag_id):
                # Limpa os campos da edição anterior para carregar os dados atuais.
                prefixo = f"agendamento_{uid}_{ag_id}"
                for campo in ("data", "valor", "rec", "desc", "cat", "pago"):
                    st.session_state.pop(f"{campo}_{prefixo}", None)
                st.session_state[f"editar_agendamento_{uid}"] = str(ag_id)

            def excluir_agendamento(uid, ag_id):
                sb = get_supabase()
                sb.table("agendamentos_inter").delete().eq("user_id", uid).eq("id", str(ag_id)).execute()

            def parse_ofx(content_bytes):
                """Extrai lançamentos de um arquivo OFX/QFX."""
                import re
                text = content_bytes.decode("utf-8", errors="ignore")
                rows = []
                txs  = re.findall(r"<STMTTRN>(.*?)</STMTTRN>", text, re.S)
                for tx in txs:
                    def get(tag):
                        pattern = r"<" + tag + r">([^<\n\r]+)"
                        m = re.search(pattern, tx)
                        return m.group(1).strip() if m else ""
                    dt_raw = get("DTPOSTED")
                    try:
                        dt = pd.to_datetime(dt_raw[:8], format="%Y%m%d")
                    except:
                        dt = None
                    valor = 0.0
                    try:
                        valor = float(get("TRNAMT").replace(",","."))
                    except:
                        pass
                    fitid = get("FITID") or get("REFNUM") or dt_raw
                    memo  = get("MEMO") or get("NAME") or ""
                    rows.append({"id": fitid, "data": dt, "valor": valor, "memo": memo,
                                 "categoria": "", "conciliado": False, "observacao": ""})
                return pd.DataFrame(rows)

            extrato_df    = load_extrato(str(user_id))
            capital_df    = load_capital(str(user_id))
            agend_df      = load_agendamentos_inter(str(user_id))

            # ── Cards de resumo ──
            # Para os TOTAIS, ignora lançamentos marcados como "Ignorar" (continuam na lista abaixo).
            _calc_df = extrato_df.copy()
            if not _calc_df.empty and "categoria" in _calc_df.columns:
                _calc_df = _calc_df[_calc_df["categoria"] != CAT_IGNORAR]
            entradas  = _calc_df[_calc_df["valor"] > 0]["valor"].sum() if not _calc_df.empty else 0.0
            saidas    = _calc_df[_calc_df["valor"] < 0]["valor"].abs().sum() if not _calc_df.empty else 0.0
            saldo     = _calc_df["valor"].sum() if not _calc_df.empty else 0.0
            pendentes = extrato_df[~extrato_df["conciliado"]] if not extrato_df.empty and "conciliado" in extrato_df.columns else pd.DataFrame()
            a_pagar   = agend_df[~agend_df["pago"]]["valor"].abs().sum() if not agend_df.empty and "pago" in agend_df.columns else 0.0

            st.markdown(f"""
        <div class="hero" style="min-height:auto;padding:28px 38px;">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:24px;">
                <div>
                    <div style="font-size:13px;font-weight:700;opacity:.85;">Banco Inter PJ</div>
                    <div style="font-size:28px;font-weight:900;">Caixa Inter</div>
                    <div style="margin-top:8px;">
                        {"<span style=\'background:rgba(255,255,255,.2);border-radius:999px;padding:4px 12px;font-size:12px;font-weight:800;\'>✅ Tudo conciliado</span>" if len(pendentes)==0 else f"<span style=\'background:#F59E0B;color:#1F2937;border-radius:999px;padding:4px 12px;font-size:12px;font-weight:800;\'>⚠️ {len(pendentes)} pendentes</span>"}
                    </div>
                </div>
                <div style="display:flex;gap:32px;flex-wrap:wrap;">
                    <div style="text-align:center;">
                        <div style="font-size:13px;font-weight:700;opacity:.85;">Entradas</div>
                        <div style="font-size:28px;font-weight:900;">R$ {entradas:,.2f}</div>
                    </div>
                    <div style="text-align:center;">
                        <div style="font-size:13px;font-weight:700;opacity:.85;">Saídas</div>
                        <div style="font-size:28px;font-weight:900;">R$ {saidas:,.2f}</div>
                    </div>
                    <div style="text-align:center;">
                        <div style="font-size:13px;font-weight:700;opacity:.85;">Saldo atual</div>
                        <div style="font-size:28px;font-weight:900;">R$ {saldo:,.2f}</div>
                    </div>
                </div>
            </div>
        </div>
        """, unsafe_allow_html=True)

            k1, k2, k3, k4 = st.columns(4)
            k1.markdown(f"""<div class="kpi-card"><div class="kpi-title">Entradas</div><div class="kpi-value">R$ {entradas:,.2f}</div></div>""", unsafe_allow_html=True)
            k2.markdown(f"""<div class="kpi-card"><div class="kpi-title">Saídas</div><div class="kpi-value" style="color:#EF4444;">R$ {saidas:,.2f}</div></div>""", unsafe_allow_html=True)
            k3.markdown(f"""<div class="kpi-card"><div class="kpi-title">A Pagar</div><div class="kpi-value" style="color:#F59E0B;">R$ {a_pagar:,.2f}</div></div>""", unsafe_allow_html=True)
            k4.markdown(f"""<div class="kpi-card"><div class="kpi-title">Saldo após pagamentos</div><div class="kpi-value" style="color:#7C3AED;">R$ {saldo - a_pagar:,.2f}</div></div>""", unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)

            # ── Calendário de Recebimentos Futuros ──
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown("**📅 Calendário de Recebimentos (Mercado Pago)**")
            st.caption("Previsão de liberação do dinheiro das vendas dos últimos 90 dias, agrupado por dia.")
            _rec_df = get_recebimentos_futuros(str(user_id), token[-8:] if token else "", token)
            if _rec_df.empty:
                st.info("Nenhum recebimento futuro previsto.")
            else:
                from datetime import date, timedelta
                _hoje_d = datetime.now(__import__("zoneinfo").ZoneInfo("America/Sao_Paulo")).date()
                _total_futuro = float(_rec_df["valor"].sum())
                _prox_7  = float(_rec_df[(_rec_df["data"] >= _hoje_d) & (_rec_df["data"] <= _hoje_d + timedelta(days=7))]["valor"].sum())
                _prox_30 = float(_rec_df[(_rec_df["data"] >= _hoje_d) & (_rec_df["data"] < _hoje_d + timedelta(days=30))]["valor"].sum())

                r1, r2, r3 = st.columns(3)
                r1.markdown(f"""<div class="kpi-card"><div class="kpi-title">Hoje + próximos 7 dias</div><div class="kpi-value" style="color:#16A34A;">R$ {_prox_7:,.2f}</div></div>""", unsafe_allow_html=True)
                r2.markdown(f"""<div class="kpi-card"><div class="kpi-title">Próximos 30 dias</div><div class="kpi-value" style="color:#16A34A;">R$ {_prox_30:,.2f}</div></div>""", unsafe_allow_html=True)
                r3.markdown(f"""<div class="kpi-card"><div class="kpi-title">Total a liberar</div><div class="kpi-value" style="color:#7C3AED;">R$ {_total_futuro:,.2f}</div></div>""", unsafe_allow_html=True)

                st.markdown("<div style='height:12px;'></div>", unsafe_allow_html=True)

                # Timeline dia a dia
                _rec_df_view = _rec_df.copy()
                _rec_df_view["Acumulado"] = _rec_df_view["valor"].cumsum()
                _rec_df_view["Data"] = _rec_df_view["data"].astype(str)
                _chart_rec = alt.Chart(_rec_df_view).mark_bar(color="#16A34A", cornerRadius=3).encode(
                    x=alt.X("Data:N", title=None, axis=alt.Axis(labelAngle=-45, labelFontSize=10)),
                    y=alt.Y("valor:Q", title="R$ a liberar", axis=alt.Axis(format=",.0f")),
                    tooltip=[
                        alt.Tooltip("Data:N", title="Dia"),
                        alt.Tooltip("valor:Q", title="Libera", format=",.2f"),
                        alt.Tooltip("Acumulado:Q", title="Acumulado até aqui", format=",.2f"),
                    ]
                ).properties(height=220)
                st.altair_chart(_chart_rec, use_container_width=True)

                # Tabela expandível
                with st.expander(f"📋 Ver detalhamento dia a dia ({len(_rec_df)} datas)", expanded=False):
                    _rec_show = _rec_df.copy()
                    _rec_show["Data"]  = _rec_show["data"].apply(lambda d: d.strftime("%d/%m/%Y (%a)"))
                    _rec_show["Valor"] = _rec_show["valor"].apply(lambda v: f"R$ {v:,.2f}")
                    _rec_show["Acumulado"] = _rec_show["valor"].cumsum().apply(lambda v: f"R$ {v:,.2f}")
                    st.dataframe(_rec_show[["Data","Valor","Acumulado"]], hide_index=True, use_container_width=True)
            st.markdown('</div>', unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)


            @st.fragment
            def render_simulacao_caixa(agendamentos):
                from zoneinfo import ZoneInfo
                hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
                st.markdown("**🔮 Caixa projetado — 90 dias**")
                st.caption("Estimativas de hoje até os próximos 89 dias. Percentuais são hipóteses, não probabilidades ou garantia de recebimento.")
                c1, c2, c3 = st.columns(3)
                caixa = c1.number_input("Caixa disponível agora (R$)", value=10000.0, step=500.0, key="cx_ini")
                fator = c2.slider("Entrada conservadora (% da média)", 0, 100, 78, key="cx_hair") / 100
                reserva = c3.number_input("Reserva mínima desejada (R$)", min_value=0.0, value=0.0, step=500.0, key="cx_reserva")
                c1, c2 = st.columns(2)
                queda = c2.slider("Queda adicional no cenário de estresse (%)", 0, 100, 20, key="cx_queda") / 100
                st.caption("Informe o saldo atual e mantenha apenas pagamentos ainda não realizados nos agendamentos. O calendário inclui hoje: confira se algum repasse de hoje já está no saldo informado para não contá-lo novamente.")
                if st.button("Atualizar recebimentos e histórico", key="cx_refresh"):
                    get_repasses_passados.clear(str(user_id), token[-8:] if token else "", token, dias=30)
                    get_recebimentos_futuros.clear(str(user_id), token[-8:] if token else "", token)
                    st.rerun()
                historico = get_repasses_passados(str(user_id), token[-8:] if token else "", token, dias=30)
                media = float(historico["valor"].sum()) / 30 if not historico.empty else 0.0
                modo = st.radio("Como definir a entrada diária após hoje + 7 dias?",
                                ["Média dos últimos 30 dias", "Informar valor manualmente"],
                                horizontal=True, key="cx_modo_entrada")
                manual = modo == "Informar valor manualmente"
                valor_manual = None
                if manual:
                    valor_manual = st.number_input("Entrada diária que deseja considerar (R$)",
                        min_value=0.0, value=round(media, 2), step=100.0, format="%.2f", key="cx_valor_manual")
                    st.caption("O valor informado será usado integralmente após o período programado, sem redução por percentual. Os recebimentos de hoje até hoje + 7 dias continuam vindo do calendário.")
                if historico.empty:
                    st.warning("Histórico indisponível ou sem repasses. Você pode informar uma entrada diária manual; não há média histórica validada.")
                    if not manual:
                        return
                saidas = {}
                vencidos = 0.0
                invalidos = 0
                if not agendamentos.empty:
                    for _, conta in agendamentos[~agendamentos["pago"]].iterrows():
                        dt = pd.to_datetime(conta["data"], errors="coerce")
                        if pd.isna(dt):
                            invalidos += 1
                            continue
                        dia = dt.date()
                        valor = abs(float(conta["valor"]))
                        if dia < hoje:
                            vencidos += valor
                            dia = hoje
                        saidas[dia] = saidas.get(dia, 0.0) + valor
                if invalidos:
                    st.error(f"Existem {invalidos} contas pendentes sem data válida. Corrija antes de usar a projeção.")
                    return
                if vencidos:
                    st.warning(f"R$ {vencidos:,.2f} em contas vencidas não pagas foram considerados como saída hoje.")
                st.warning("A projeção desconta somente contas cadastradas. Cadastre todas as parcelas dos 90 dias, inclusive despesas mensais: marcar 'recorrente' não gera parcelas automaticamente. De hoje até hoje + 7 dias (8 datas) usamos somente o calendário; a partir de hoje + 8 dias, somente a entrada diária escolhida.")
                programados = {pd.to_datetime(r["data"]).date(): float(r["valor"])
                               for _, r in _rec_df.iterrows()}
                if _rec_df.empty:
                    st.warning("Calendário vazio: hoje e os próximos 7 dias terão entrada zero. Atualize e confira a consulta antes de decidir.")
                entradas = {"Base": media, "Conservador": media * fator,
                            "Estresse": media * fator * (1 - queda)}
                cenarios = {nome: projetar_caixa(caixa, entrada, saidas, 90, programados, hoje)
                            for nome, entrada in entradas.items()}
                if manual:
                    entradas = {"Manual": valor_manual}
                    cenarios = {"Manual": projetar_caixa(caixa, valor_manual, saidas, 90, programados, hoje)}
                    selecionado = "Manual"
                else:
                    selecionado = st.radio("Cenário para os indicadores", list(cenarios), index=0, horizontal=True, key="cx_cenario")
                proj = cenarios[selecionado]
                m1, m2, m3 = st.columns(3)
                m1.metric("Programado: hoje + 7 dias", f"R$ {proj.iloc[:8]['entra'].sum():,.2f}")
                m2.metric("Média diária dos últimos 30 dias", f"R$ {media:,.2f}" if not historico.empty else "Indisponível")
                m3.metric("Entrada diária após hoje + 7 dias", f"R$ {entradas[selecionado]:,.2f}")
                st.caption(f"Histórico: {hoje - timedelta(days=30):%d/%m/%Y} a {hoje - timedelta(days=1):%d/%m/%Y}. "
                           f"Total encontrado: R$ {historico['valor'].sum():,.2f} ÷ 30 dias corridos (inclui dias sem repasse). "
                           f"Calendário: {hoje:%d/%m} a {hoje + timedelta(days=7):%d/%m}. "
                           f"Projeção pela entrada diária escolhida a partir de {hoje + timedelta(days=8):%d/%m}. "
                           "No modo automático, percentuais alteram somente a projeção após o período programado. No modo manual, usamos exatamente o valor informado.")
                minimo = min(caixa, float(proj["saldo"].min()))
                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Menor saldo (inclui saldo inicial)", f"R$ {minimo:,.2f}")
                for col, n in [(c2, 30), (c3, 60), (c4, 90)]:
                    col.metric(f"Saldo ao fim de {n} dias", f"R$ {proj.iloc[n-1]['saldo']:,.2f}")
                negativos = proj[proj["saldo"] < 0]
                if caixa < 0 or not negativos.empty:
                    primeira = hoje if caixa < 0 else negativos.iloc[0]["data"]
                    st.error(f"Primeira falta de caixa: {primeira:%d/%m/%Y}. Necessidade máxima para não ficar negativo: R$ {max(0.0, -minimo):,.2f}.")
                else:
                    st.success("O saldo diário permanece não negativo neste cenário, considerando as contas cadastradas.")
                st.metric("Valor adicional para preservar a reserva em todo o período", f"R$ {max(0.0, reserva - minimo):,.2f}")
                st.caption("O gráfico mostra saldos ao fim de cada dia. A média é uma estimativa e depende da cobertura do histórico retornado pela API.")
                linhas = pd.concat([df.assign(cenario=nome) for nome, df in cenarios.items()], ignore_index=True)
                grafico = alt.Chart(linhas).mark_line().encode(
                    x=alt.X("data:T", title="Data"), y=alt.Y("saldo:Q", title="Saldo projetado (R$)"),
                    color=alt.Color("cenario:N", title="Cenário"),
                    tooltip=[alt.Tooltip("data:T", format="%d/%m/%Y"), "cenario:N", alt.Tooltip("saldo:Q", format=",.2f")])
                limites = alt.Chart(pd.DataFrame({"valor": [0, reserva]})).mark_rule(color="#DC2626", strokeDash=[4, 4]).encode(y="valor:Q")
                st.altair_chart((grafico + limites).properties(height=300), use_container_width=True)
                with st.expander("Ver projeção diária e baixar"):
                    st.dataframe(proj, hide_index=True, use_container_width=True)
                    st.download_button("Baixar cenário (CSV)", proj.to_csv(index=False, sep=";", decimal=","),
                                       file_name="caixa_90_dias.csv", mime="text/csv", key="cx_csv")

            render_simulacao_caixa(agend_df)

            # ── Upload OFX ──
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown("**📂 Importar Extrato Inter (OFX)**")
            st.caption("Importe o extrato do Banco Inter PJ em formato OFX. Lançamentos novos são adicionados automaticamente sem duplicar.")
            ofx_file = st.file_uploader("Selecione o arquivo OFX", type=["ofx","qfx"], key="ofx_upload")
            if ofx_file:
                novos_df = parse_ofx(ofx_file.read())
                ids_existentes = set(extrato_df["id"].astype(str)) if not extrato_df.empty else set()
                novos = novos_df[~novos_df["id"].astype(str).isin(ids_existentes)]
                if novos.empty:
                    st.info("Nenhum lançamento novo encontrado — extrato já importado.")
                else:
                    st.success(f"{len(novos)} novos lançamentos encontrados.")
                    if st.button(f"✅ Importar {len(novos)} lançamentos", type="primary"):
                        for _, row in novos.iterrows():
                            save_lancamento(str(user_id), {
                                "id":          str(row["id"]),
                                "data":        row["data"].strftime("%Y-%m-%d") if pd.notna(row["data"]) else None,
                                "valor":       float(row["valor"]),
                                "memo":        str(row["memo"]),
                                "categoria":   "",
                                "conciliado":  False,
                                "observacao":  "",
                            })
                        st.success("Extrato importado!")
                        st.rerun(scope="fragment")
            st.markdown('</div>', unsafe_allow_html=True)

            # ── Conciliação do Extrato ──
            st.markdown('<div class="card">', unsafe_allow_html=True)
            pendentes_count = len(extrato_df[~extrato_df["conciliado"]]) if not extrato_df.empty and "conciliado" in extrato_df.columns else 0
            total_count = len(extrato_df) if not extrato_df.empty else 0
            _status_label = f"· {pendentes_count} pendentes" if pendentes_count > 0 else "· tudo conciliado ✅"
            with st.expander(f"📋 Conciliação do Extrato — {total_count} lançamentos {_status_label}", expanded=False):
                st.caption("Categorize cada lançamento. Entradas em verde, saídas em vermelho. Marque como conciliado após identificar.")
                if extrato_df.empty:
                    st.info("Nenhum lançamento importado ainda. Faça upload do OFX acima.")
                else:
                    # Filtros
                    fc1, fc2 = st.columns(2)
                    with fc1:
                        filtro_status = st.radio("Filtrar por:", ["Todos", "Pendentes", "Conciliados"],
                                                 horizontal=True, key="filtro_conciliacao")
                    with fc2:
                        filtro_cat = st.selectbox("Categoria:", ["Todas"] + CATEGORIAS_INTER, key="filtro_cat")

                    df_show = extrato_df.copy()
                    if filtro_status == "Pendentes":
                        df_show = df_show[~df_show["conciliado"]]
                    elif filtro_status == "Conciliados":
                        df_show = df_show[df_show["conciliado"]]
                    if filtro_cat != "Todas":
                        df_show = df_show[df_show["categoria"] == filtro_cat]

                    st.markdown(f"**{len(df_show)} lançamentos**")

                    # Tabela de conciliação
                    for idx, row in df_show.iterrows():
                        cor_val = "#16A34A" if row["valor"] >= 0 else "#DC2626"
                        sinal   = "+" if row["valor"] >= 0 else ""
                        concil  = row["conciliado"]
                        bg      = "#F0FDF4" if concil else "white"

                        with st.container():
                            c1, c2, c3, c4, c5 = st.columns([1.2, 1, 3, 2, 1.5])
                            with c1:
                                st.markdown(f"<div style='padding:8px 0;font-size:13px;color:#64748B;'>{pd.to_datetime(row['data']).strftime('%d/%m/%Y') if pd.notna(row['data']) else '–'}</div>", unsafe_allow_html=True)
                            with c2:
                                st.markdown(f"<div style='padding:8px 0;font-weight:800;color:{cor_val};'>{sinal}R$ {abs(row['valor']):,.2f}</div>", unsafe_allow_html=True)
                            with c3:
                                st.markdown(f"<div style='padding:8px 0;font-size:13px;color:#0F172A;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;'>{str(row['memo'])[:60]}</div>", unsafe_allow_html=True)
                            with c4:
                                cat_sel = st.selectbox("", [""] + CATEGORIAS_INTER,
                                                       index=([""] + CATEGORIAS_INTER).index(row["categoria"]) if row["categoria"] in CATEGORIAS_INTER else 0,
                                                       key=f"cat_{row['id']}", label_visibility="collapsed")
                            with c5:
                                concil_btn = st.checkbox("✅ Conciliado", value=bool(concil), key=f"conc_{row['id']}")

                            obs_key = f"obs_{row['id']}"
                            obs_val = st.text_input("", value=str(row["observacao"] or ""),
                                                    placeholder="Observação (opcional)",
                                                    key=obs_key, label_visibility="collapsed")

                            if cat_sel != row["categoria"] or concil_btn != concil or obs_val != str(row["observacao"] or ""):
                                update_lancamento(str(user_id), str(row["id"]), cat_sel, obs_val, concil_btn)
                                st.rerun(scope="fragment")

                            st.markdown("<hr style='margin:4px 0;border:none;border-top:1px solid #F1F5F9;'>", unsafe_allow_html=True)

            st.markdown('</div>', unsafe_allow_html=True)


            # ── Agendamentos ──
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown('<div class="small-title">Agendamentos</div>', unsafe_allow_html=True)

            with st.expander("➕ Novo agendamento"):
                with st.form("form_agend", clear_on_submit=True):
                    ag1, ag2, ag3 = st.columns(3)
                    with ag1:
                        ag_data  = st.date_input("Data vencimento", value=date.today())
                        ag_valor = st.number_input("Valor (R$)", step=0.01, format="%.2f")
                    with ag2:
                        ag_desc  = st.text_input("Descrição")
                        ag_cat   = st.selectbox("Categoria", CATEGORIAS_INTER)
                    with ag3:
                        ag_rec   = st.checkbox("Recorrente (mensal)")
                    if st.form_submit_button("💾 Agendar", type="primary", use_container_width=True):
                        if ag_valor == 0 or not ag_desc:
                            st.error("Informe valor e descrição.")
                        else:
                            save_agendamento(str(user_id), {
                                "data": ag_data.strftime("%Y-%m-%d"),
                                "valor": ag_valor,
                                "descricao": ag_desc,
                                "categoria": ag_cat,
                                "recorrente": ag_rec,
                                "pago": False,
                            })
                            st.success("Agendamento salvo!")
                            st.rerun(scope="fragment")

            if not agend_df.empty:
                for _, ag in agend_df[~agend_df["pago"]].iterrows():
                    venc = pd.to_datetime(ag["data"])
                    dias = (venc - pd.Timestamp.now()).days
                    cor  = "#EF4444" if dias < 0 else "#F59E0B" if dias <= 3 else "#64748B"
                    ac1, ac2, ac3, ac4, ac5 = st.columns([1.5, 3, 1.5, 1, 0.5])
                    with ac1:
                        st.markdown(f"<div style='color:{cor};font-weight:800;font-size:13px;padding:6px 0;'>{venc.strftime('%d/%m/%Y')}</div>", unsafe_allow_html=True)
                    with ac2:
                        st.markdown(f"<div style='padding:6px 0;font-size:13px;'>{ag['descricao']} <span style='color:#94A3B8;'>{ag['categoria']}</span></div>", unsafe_allow_html=True)
                    with ac3:
                        st.markdown(f"<div style='color:#EF4444;font-weight:800;padding:6px 0;'>R$ {abs(ag['valor']):,.2f}</div>", unsafe_allow_html=True)
                    with ac4:
                        if st.button("✅ Pago", key=f"pago_{ag['id']}"):
                            get_supabase().table("agendamentos_inter").update({"pago": True}).eq("user_id", str(user_id)).eq("id", str(ag["id"])).execute()
                            st.rerun(scope="fragment")
                    with ac5:
                        st.button("✏️", key=f"editar_pendente_{ag['id']}", help="Editar agendamento",
                                  on_click=abrir_edicao_agendamento, args=(str(user_id), ag["id"]))
                    editar_agendamento(str(user_id), ag)
            else:
                st.info("Nenhum agendamento pendente.")

            # Agendamentos JÁ PAGOS — ficam ocultos da lista principal, mas podem ser
            # excluídos aqui (ex.: lançamento duplicado marcado como pago por engano).
            if not agend_df.empty and "pago" in agend_df.columns:
                _pagos = agend_df[agend_df["pago"] == True]
                if not _pagos.empty:
                    with st.expander(f"✅ Agendamentos pagos ({len(_pagos)}) — clique para ver, editar ou excluir"):
                        for _, ag in _pagos.iterrows():
                            venc = pd.to_datetime(ag["data"])
                            pc1, pc2, pc3, pc4, pc5 = st.columns([1.5, 3, 1.5, 1, 0.5])
                            with pc1:
                                st.markdown(f"<div style='color:#64748B;font-size:13px;padding:6px 0;'>{venc.strftime('%d/%m/%Y')}</div>", unsafe_allow_html=True)
                            with pc2:
                                st.markdown(f"<div style='padding:6px 0;font-size:13px;'>{ag['descricao']} <span style='color:#94A3B8;'>{ag['categoria']}</span></div>", unsafe_allow_html=True)
                            with pc3:
                                st.markdown(f"<div style='color:#16A34A;font-weight:800;padding:6px 0;'>R$ {abs(ag['valor']):,.2f} ✓</div>", unsafe_allow_html=True)
                            with pc4:
                                if st.button("🗑️ Excluir", key=f"del_{ag['id']}"):
                                    excluir_agendamento(str(user_id), ag["id"])
                                    st.rerun(scope="fragment")
                            with pc5:
                                st.button("✏️", key=f"editar_pago_{ag['id']}", help="Editar agendamento",
                                          on_click=abrir_edicao_agendamento, args=(str(user_id), ag["id"]))
                            editar_agendamento(str(user_id), ag)
            st.markdown('</div>', unsafe_allow_html=True)

            # ── Capital Investido ──
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.markdown('<div class="small-title">Capital Investido & ROI</div>', unsafe_allow_html=True)

            with st.expander("➕ Registrar aporte / retirada"):
                with st.form("form_capital", clear_on_submit=True):
                    cap1, cap2 = st.columns(2)
                    with cap1:
                        cap_data  = st.date_input("Data", value=date.today())
                        cap_valor = st.number_input("Valor (R$) — negativo para retirada", step=0.01, format="%.2f")
                    with cap2:
                        cap_desc = st.text_input("Descrição", placeholder="ex: Compra lote S_001")
                        cap_cat  = st.selectbox("Categoria", ["Compra de estoque","Taxa/Tarifa","Retirada","Aporte","Outro"])
                    if st.form_submit_button("💾 Registrar", type="primary", use_container_width=True):
                        if cap_valor == 0:
                            st.error("Valor não pode ser zero.")
                        else:
                            save_capital(str(user_id), {
                                "data": cap_data.strftime("%Y-%m-%d"),
                                "valor": cap_valor,
                                "descricao": cap_desc,
                                "categoria": cap_cat,
                            })
                            st.success(f"R$ {cap_valor:.2f} registrado.")
                            st.rerun(scope="fragment")

            if not capital_df.empty:
                total_inv   = capital_df[capital_df["valor"] > 0]["valor"].sum()
                total_ret   = capital_df[capital_df["valor"] < 0]["valor"].abs().sum()
                saldo_cap   = capital_df["valor"].sum()
                # Lucro acumulado — usa session_state se disponível (calculado na aba financeiro)
                lucro_acum  = st.session_state.get("lucro_acumulado", 0.0)
                roi         = (lucro_acum / total_inv * 100) if total_inv > 0 else 0.0
                cor_roi     = "#16A34A" if roi >= 0 else "#DC2626"

                # Calcula estoque em caixa
                sb = get_supabase()
                estoq_resp = sb.table("custos_sku").select("sku,custo_produto,qtd_disponivel").eq("user_id", str(user_id)).gt("qtd_disponivel", 0).execute()
                estoque_caixa = sum(float(r["qtd_disponivel"]) * float(r["custo_produto"]) for r in (estoq_resp.data or []))
                qtd_estoque   = sum(float(r["qtd_disponivel"]) for r in (estoq_resp.data or []))

                # Média de vendas 15 dias — só conta qtd, NÃO processa FIFO
                import zoneinfo as _tz
                _agora = datetime.now(_tz.ZoneInfo("America/Sao_Paulo"))
                _d15   = _agora - timedelta(days=15)
                _from  = _d15.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")
                _to    = _agora.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")
                with st.spinner("Calculando média de vendas (15 dias)..."):
                    _orders15 = get_orders(str(user_id), token, _from, _to)
                qtd_15d = sum(
                    int(item.get("quantity", 1) or 1)
                    for o in _orders15 if o.get("status") != "cancelled"
                    for item in o.get("order_items", [])
                )
                media_diaria = qtd_15d / 15
                dias_estoque = int(qtd_estoque / media_diaria) if media_diaria > 0 else 0
                cor_dias = "#16A34A" if dias_estoque >= 20 else "#F59E0B" if dias_estoque >= 10 else "#DC2626"

                ci1, ci2, ci3 = st.columns(3)
                ci1.markdown(f"""<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:16px;padding:24px;text-align:center;">
                <div style="font-size:11px;font-weight:800;color:#64748B;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px;">Total Investido</div>
                <div style="font-size:32px;font-weight:900;color:#0F172A;letter-spacing:-1px;">R$ {total_inv:,.2f}</div>
            </div>""", unsafe_allow_html=True)
                ci2.markdown(f"""<div style="background:#FFF7ED;border:1px solid #FED7AA;border-radius:16px;padding:24px;text-align:center;">
                <div style="font-size:11px;font-weight:800;color:#C2410C;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px;">Estoque em Caixa</div>
                <div style="font-size:32px;font-weight:900;color:#0F172A;letter-spacing:-1px;">R$ {estoque_caixa:,.2f}</div>
                <div style="font-size:12px;color:#92400E;margin-top:4px;font-weight:600;">{int(qtd_estoque)} unidades disponíveis</div>
            </div>""", unsafe_allow_html=True)
                ci3.markdown(f"""<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:16px;padding:24px;text-align:center;">
                <div style="font-size:11px;font-weight:800;color:#64748B;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px;">Dias de Estoque</div>
                <div style="font-size:40px;font-weight:900;color:{cor_dias};letter-spacing:-1px;">{dias_estoque}</div>
                <div style="font-size:12px;color:#64748B;margin-top:4px;font-weight:600;">média {media_diaria:.1f} un/dia (15d)</div>
            </div>""", unsafe_allow_html=True)
                st.markdown("<br>", unsafe_allow_html=True)

                # Tabela de lançamentos estilizada
                linhas_cap = ""
                for _, row in capital_df.sort_values("data", ascending=False).iterrows():
                    val  = float(row["valor"])
                    cor  = "#16A34A" if val >= 0 else "#DC2626"
                    sinal = "+" if val >= 0 else ""
                    data_fmt = pd.to_datetime(row["data"]).strftime("%d/%m/%Y") if pd.notna(row["data"]) else "–"
                    linhas_cap += f"""
                <tr style="border-bottom:1px solid #F1F5F9;">
                    <td style="padding:14px 12px;color:#64748B;font-size:13px;">{data_fmt}</td>
                    <td style="padding:14px 12px;font-weight:600;color:#0F172A;">{row.get('descricao','')}</td>
                    <td style="padding:14px 12px;">
                        <span style="background:#EDE9FE;color:#6D28D9;border-radius:999px;padding:3px 10px;font-size:12px;font-weight:700;">
                            {row.get('categoria','')}
                        </span>
                    </td>
                    <td style="padding:14px 12px;text-align:right;font-weight:800;color:{cor};">{sinal}R$ {abs(val):,.2f}</td>
                </tr>"""

                st.markdown(f"""
            <div style="border-radius:16px;border:1px solid #E7ECF5;overflow:hidden;">
                <table style="width:100%;border-collapse:collapse;font-family:'Inter',sans-serif;font-size:14px;">
                    <thead>
                        <tr style="background:#F8FAFC;border-bottom:2px solid #E2E8F0;">
                            <th style="padding:12px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Data</th>
                            <th style="padding:12px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Descrição</th>
                            <th style="padding:12px;text-align:left;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Categoria</th>
                            <th style="padding:12px;text-align:right;color:#64748B;font-size:11px;font-weight:800;text-transform:uppercase;">Valor</th>
                        </tr>
                    </thead>
                    <tbody>{linhas_cap}</tbody>
                </table>
            </div>
            """, unsafe_allow_html=True)

            else:
                st.info("Nenhum lançamento registrado ainda. Use o formulário acima para começar.")
            st.markdown('</div>', unsafe_allow_html=True)


        render_caixa()

    # ══════════════════════════════════════════
    # ABA: FECHAMENTO MENSAL
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "fechamento":
        import calendar
        from datetime import date as _date

        # ── Funções Supabase para fechamentos ──
        def get_fechamentos(uid):
            try:
                r = get_supabase().table("fechamentos_mensais")\
                    .select("*").eq("user_id", uid).order("ano_mes", desc=True).execute()
                return r.data or []
            except Exception:
                return []

        def save_fechamento(uid, dados):
            # Uma linha por usuário/mês; nunca apagar um fechamento após erro de gravação.
            try:
                get_supabase().table("fechamentos_mensais").upsert(
                    {"user_id": uid, **st.session_state.get(f"financeiro_reaberto_{dados['ano_mes']}", {}), **dados}, on_conflict="user_id,ano_mes"
                ).execute()
                st.session_state["fech_erro"] = None
                return True
            except Exception as exc:
                st.session_state["fech_erro"] = str(exc)
                return False

        CATEGORIAS_OPERACIONAIS = (
            "Contabilidade", "Sistemas/assinaturas", "Armazenagem/depósito", "Outras despesas"
        )

        def despesas_total(registro):
            return sum(float(v or 0) for v in (registro.get("despesas_operacionais") or {}).values())

        def resultado_operacional(registro):
            # Preserva o resultado original, inclusive a conciliação de fretes reversos.
            return float(registro.get("lucro_liquido") or 0) - despesas_total(registro)

        def margem_operacional(registro):
            receita = float(registro.get("faturamento_bruto") or 0) - float(registro.get("devolucoes") or 0)
            return resultado_operacional(registro) / receita * 100 if receita > 0 else 0.0

        fechamentos = get_fechamentos(str(user_id))
        fechamentos_map = {f["ano_mes"]: f for f in fechamentos}

        # ── Navegação de mês ──
        hoje = _date.today()
        if "fech_ano" not in st.session_state:
            st.session_state["fech_ano"]  = hoje.year
            st.session_state["fech_mes"]  = hoje.month - 1 if hoje.month > 1 else 12
            if hoje.month == 1:
                st.session_state["fech_ano"] = hoje.year - 1

        ano  = st.session_state["fech_ano"]
        mes  = st.session_state["fech_mes"]
        ano_mes = f"{ano}-{mes:02d}"
        nome_mes = ["", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
                    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"][mes]

        fechado = ano_mes in fechamentos_map
        dados_fech = fechamentos_map.get(ano_mes, {})

        # ── Topo ──
        st.markdown('<div style="padding:0 0 1.5rem 0;">', unsafe_allow_html=True)
        t1, t2, t3 = st.columns([0.5, 2, 1])
        with t1:
            if st.button("◀", key="fech_prev"):
                if mes == 1:
                    st.session_state["fech_mes"] = 12
                    st.session_state["fech_ano"] = ano - 1
                else:
                    st.session_state["fech_mes"] = mes - 1
                st.rerun()
        with t2:
            st.markdown(f"""
        <div style='text-align:center;'>
          <div style='font-size:22px;font-weight:700;color:var(--color-text-primary,#0F172A);'>{nome_mes} {ano}</div>
          <div style='font-size:12px;color:#64748B;margin-top:2px;'>
            {"✅ Fechado em " + dados_fech.get("fechado_em","")[:10] if fechado else "⏳ Aguardando fechamento"}
          </div>
        </div>""", unsafe_allow_html=True)
        with t3:
            if st.button("▶", key="fech_next"):
                if mes == 12:
                    st.session_state["fech_mes"] = 1
                    st.session_state["fech_ano"] = ano + 1
                else:
                    st.session_state["fech_mes"] = mes + 1
                st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

        if fechado:
            # ── Exibir fechamento salvo ──
            d = dados_fech
            fat         = float(d.get("faturamento_bruto", 0))
            devol       = float(d.get("devolucoes", 0))
            cancel_val  = float(d.get("cancelamentos_valor", 0))
            fat_liq     = fat - devol  # cancelamentos não entram no faturamento, só devoluções saem
            tarifas     = float(d.get("tarifas_ml", 0))
            fretes      = float(d.get("frete_ml", 0))
            ads_cost    = float(d.get("ads_cost", 0))
            custos      = float(d.get("custo_produto", 0))
            impostos    = float(d.get("impostos", 0))
            lucro       = float(d.get("lucro_liquido", 0))
            # Fechamentos automáticos guardam o lucro já descontado do frete reverso,
            # mas a coluna frete_ml contém somente o frete de ida. A diferença
            # concilia o custo reverso líquido, inclusive nos meses já fechados.
            # Fechamentos manuais não têm essa separação e não permitem inferi-la.
            frete_reverso = None
            if "devolvidas" in d and "ads_cost" in d:
                diferenca_frete = round(
                    fat - tarifas - fretes - ads_cost - custos - impostos - lucro, 2
                )
                if diferenca_frete >= -0.01:
                    frete_reverso = max(diferenca_frete, 0.0)
            total_operacionais = despesas_total(d)
            lucro = resultado_operacional(d)
            margem = margem_operacional(d)
            pedidos     = int(d.get("pedidos", 0))
            canceladas_n = int(d.get("canceladas", 0))
            devolvidas_n = int(d.get("devolvidas", 0))
            ticket      = float(d.get("ticket_medio", 0))
            estoque     = float(d.get("estoque_valor", 0))

            # Waterfall (7 colunas: Faturamento | Cancel | Devol | Receita Líq | Tarif+Frete | Custo+Imp | Lucro)
            st.markdown(f"""
        <div style='display:grid;grid-template-columns:repeat(7,1fr);border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;margin-bottom:20px;'>
          <div style='padding:16px 14px;background:white;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Faturamento bruto</div>
            <div style='font-size:20px;font-weight:800;color:#0F172A;'>R$ {fat:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>{pedidos} aprovados</div>
            <div style='height:3px;background:#7C3AED;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:white;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Cancelamentos</div>
            <div style='font-size:20px;font-weight:800;color:#94A3B8;'>R$ {cancel_val:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>{canceladas_n} não enviados</div>
            <div style='height:3px;background:#CBD5E1;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:white;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Devoluções</div>
            <div style='font-size:20px;font-weight:800;color:#DC2626;'>− R$ {devol:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>{devolvidas_n} devolvidos</div>
            <div style='height:3px;background:#FCA5A5;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:#F8FAFC;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Receita líquida</div>
            <div style='font-size:20px;font-weight:800;color:#0F172A;'>R$ {fat_liq:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>após devoluções</div>
            <div style='height:3px;background:#94A3B8;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:white;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Tarifas + Frete + ADS</div>
            <div style='font-size:20px;font-weight:800;color:#DC2626;'>− R$ {tarifas+fretes+ads_cost:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>ML + envios + ads</div>
            <div style='height:3px;background:#FCA5A5;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:white;border-right:1px solid #E2E8F0;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Custo + Impostos</div>
            <div style='font-size:20px;font-weight:800;color:#DC2626;'>− R$ {custos+impostos:,.0f}</div>
            <div style='font-size:11px;color:#64748B;margin-top:2px;'>produto + 4%</div>
            <div style='height:3px;background:#FCA5A5;border-radius:99px;margin-top:10px;'></div>
          </div>
          <div style='padding:16px 14px;background:#F0FDF4;'>
            <div style='font-size:10px;color:#64748B;letter-spacing:.5px;text-transform:uppercase;margin-bottom:6px;'>Resultado operacional</div>
            <div style='font-size:20px;font-weight:800;color:#16A34A;'>R$ {lucro:,.0f}</div>
            <div style='font-size:11px;color:#16A34A;font-weight:700;margin-top:2px;'>margem {margem:.1f}%</div>
            <div style='height:3px;background:#16A34A;border-radius:99px;margin-top:10px;'></div>
          </div>
        </div>
        """, unsafe_allow_html=True)

            # Métricas rápidas
            _total_coorte = pedidos + canceladas_n + devolvidas_n
            _taxa_devol   = (devolvidas_n / _total_coorte * 100) if _total_coorte else 0
            _taxa_cancel  = (canceladas_n / _total_coorte * 100) if _total_coorte else 0
            _ads_pct = (ads_cost / fat * 100) if fat else 0
            m1, m2, m3, m4, m5 = st.columns(5)
            for col, label, val, sub in [
                (m1, "Ticket médio",        f"R$ {ticket:,.2f}",     f"lucro/venda R$ {lucro/pedidos:.2f}" if pedidos else "–"),
                (m2, "Taxa de devolução",   f"{_taxa_devol:.1f}%",   f"{devolvidas_n} devol · {_total_coorte} total · {_taxa_cancel:.1f}% cancel"),
                (m3, "ADS (Product Ads)",   f"R$ {ads_cost:,.0f}",   f"{_ads_pct:.1f}% do faturamento"),
                (m4, "Frete reverso no fechamento", f"R$ {frete_reverso:,.2f}" if frete_reverso is not None else "Não registrado",
                                          "diferença inferida; confira os pedidos" if frete_reverso is not None else "total por pedido não foi salvo"),
                (m5, "Margem operacional",      f"{margem:.1f}%",        f"lucro R$ {lucro:,.0f}"),
            ]:
                col.markdown(f"""
            <div style='background:#F8FAFC;border-radius:12px;padding:14px 16px;'>
              <div style='font-size:11px;color:#64748B;margin-bottom:6px;'>{label}</div>
              <div style='font-size:22px;font-weight:800;color:#0F172A;'>{val}</div>
              <div style='font-size:11px;color:#94A3B8;margin-top:3px;'>{sub}</div>
            </div>""", unsafe_allow_html=True)

            st.markdown("<br>", unsafe_allow_html=True)

            with st.expander("Conferir fretes reversos por pedido"):
                st.caption("Consulta a situação atual das devoluções de vendas feitas neste mês. "
                           "Reembolsos posteriores podem diferir do fechamento salvo.")
                if st.button("Consultar devoluções", key=f"conferir_reverso_{ano_mes}"):
                    inicio_mes = f"{ano_mes}-01T00:00:00.000-03:00"
                    fim_mes = f"{ano_mes}-{calendar.monthrange(ano, mes)[1]:02d}T23:59:59.000-03:00"
                    with st.spinner("Conferindo devoluções no Mercado Livre..."):
                        pedidos_mes = get_orders(str(user_id), token, inicio_mes, fim_mes)
                        reembolsos_mes = get_orders_reembolsados(pedidos_mes)
                        ids_mes = tuple(sorted(str(o.get("id")) for o in pedidos_mes
                            if o.get("status") == "cancelled" or str(o.get("id")) in reembolsos_mes))
                        custos_mes = get_custos_devolucao(ids_mes, token[-8:] if token else "", token)
                        envios_mes = tuple(sorted({o.get("shipping", {}).get("id") for o in pedidos_mes
                                                   if o.get("shipping", {}).get("id")}))
                        info_envios_mes = fetch_shipments_batch(envios_mes, token[-8:] if token else "", token)
                        linhas_mes = parse_orders(pedidos_mes, reembolsados=reembolsos_mes,
                                                  shipments_info=info_envios_mes,
                                                  custos_devolucao=custos_mes)
                    if linhas_mes.empty:
                        st.info("Nenhum pedido encontrado neste mês.")
                    else:
                        devol_mes = linhas_mes[linhas_mes["Categoria"] == "devolvida"]
                        if devol_mes.empty:
                            st.info("Nenhuma devolução identificada entre as vendas deste mês.")
                        else:
                            resumo_reverso = (devol_mes.groupby("Venda", as_index=False)
                                .agg({"Frete": "sum", "Frete reverso original": "max",
                                      "Situação frete reverso": "first",
                                      "Frete reverso confirmado": "first"}))
                            cobrados = resumo_reverso[(resumo_reverso["Frete"] > 0) &
                                                      resumo_reverso["Frete reverso confirmado"]]
                            st.metric("Fretes cobrados atualmente", f"{len(cobrados)} pedido(s) · R$ {cobrados['Frete'].sum():,.2f}")
                            st.dataframe(resumo_reverso.rename(columns={
                                "Venda": "Pedido", "Frete": "Custo líquido (R$)",
                                "Frete reverso original": "Custo original (R$)",
                                "Situação frete reverso": "Situação",
                                "Frete reverso confirmado": "Confirmado pela API",
                            }), hide_index=True, use_container_width=True)

            # DRE + Histórico lado a lado
            col_dre, col_hist = st.columns(2)

            with col_dre:
                st.markdown('<div class="card">', unsafe_allow_html=True)
                st.markdown(f"**📋 DRE · {nome_mes} {ano}**")
                linhas_dre = [
                    ("Receita bruta",     f"R$ {fat:,.2f}",              False),
                    ("  Cancelamentos",   f"(R$ {cancel_val:,.2f} · não enviados)", "info"),
                    ("  Devoluções",      f"− R$ {devol:,.2f}",          True),
                    ("Receita líquida",   f"R$ {fat_liq:,.2f}",          False),
                    ("  Tarifas ML",      f"− R$ {tarifas:,.2f}",        True),
                    ("  Frete ML",        f"− R$ {fretes:,.2f}",         True),
                    ("  ADS (Product Ads)", f"− R$ {ads_cost:,.2f}",     True),
                    ("  Custo produto",   f"− R$ {custos:,.2f}",         True),
                    ("  Impostos (4%)",   f"− R$ {impostos:,.2f}",       True),
                    ("Resultado operacional",     f"R$ {lucro:,.2f}",            False),
                ]
                for label, valor, negativo in linhas_dre:
                    if label == "Resultado operacional":
                        with st.expander(f"Despesas operacionais · − R$ {total_operacionais:,.2f}"):
                            for categoria, valor_despesa in (d.get("despesas_operacionais") or {}).items():
                                st.text(f"{categoria}: R$ {float(valor_despesa or 0):,.2f}")
                            if not total_operacionais:
                                st.caption("Nenhuma despesa registrada. Edite os valores abaixo.")
                    peso = "font-weight:800;" if "líquida" in label or "bruta" in label or "Resultado" in label else ""
                    if negativo == "info":
                        cor = "color:#94A3B8;font-style:italic;"
                    elif negativo:
                        cor = "color:#DC2626;"
                    elif "Resultado" in label:
                        cor = "color:#16A34A;"
                    else:
                        cor = ""
                    borda = "border-top:2px solid #E2E8F0;margin-top:4px;padding-top:8px;" if "líquida" in label or "Resultado" in label else ""
                    st.markdown(f"""
                <div style='display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #F1F5F9;font-size:13px;{borda}'>
                  <span style='color:#64748B;{peso}'>{label}</span>
                  <span style='{cor}{peso}'>{valor}</span>
                </div>""", unsafe_allow_html=True)
                st.markdown('</div>', unsafe_allow_html=True)

            with col_hist:
                st.markdown('<div class="card">', unsafe_allow_html=True)
                st.markdown("**📈 Histórico mensal**")
                if fechamentos:
                    max_fat = max(float(f.get("faturamento_bruto", 0)) for f in fechamentos)
                    # Helper: gera HTML do delta (seta + %)
                    def _delta_html(atual, anterior):
                        if anterior is None or anterior == 0:
                            return ""
                        var = (atual - anterior) / abs(anterior) * 100
                        if abs(var) < 0.05:
                            return ""
                        if var > 0:
                            return f"<span style='color:#16A34A;font-size:10px;font-weight:700;margin-left:4px;white-space:nowrap;'>▲ {var:.1f}%</span>"
                        else:
                            return f"<span style='color:#DC2626;font-size:10px;font-weight:700;margin-left:4px;white-space:nowrap;'>▼ {abs(var):.1f}%</span>"

                    fech_list = fechamentos[:6]
                    for i, f in enumerate(fech_list):
                        fm = f["ano_mes"]
                        ano_h, mes_h = int(fm[:4]), int(fm[5:7])
                        nome_h = ["","Jan","Fev","Mar","Abr","Mai","Jun","Jul","Ago","Set","Out","Nov","Dez"][mes_h]
                        fat_h  = float(f.get("faturamento_bruto", 0))
                        luc_h  = resultado_operacional(f)
                        mar_h  = margem_operacional(f)
                        pct    = int(fat_h / max_fat * 100) if max_fat > 0 else 0
                        atual  = fm == ano_mes
                        # Mês anterior (lista vem ordenada do mais recente pro mais antigo)
                        prev = fechamentos[i+1] if i+1 < len(fechamentos) else None
                        fat_prev = float(prev.get("faturamento_bruto", 0)) if prev else None
                        luc_prev = resultado_operacional(prev)    if prev else None
                        mar_prev = margem_operacional(prev)           if prev else None
                        d_fat = _delta_html(fat_h, fat_prev)
                        d_luc = _delta_html(luc_h, luc_prev)
                        d_mar = _delta_html(mar_h, mar_prev)

                        st.markdown(f"""
                    <div style='display:grid;grid-template-columns:55px 1fr 110px 90px;gap:8px;align-items:center;padding:7px 0;border-bottom:1px solid #F1F5F9;font-size:12px;'>
                      <span style='{"font-weight:800;color:#7C3AED;" if atual else "color:#64748B;"}'>{nome_h} {str(ano_h)[2:]}</span>
                      <div>
                        <div style='font-size:10px;color:#94A3B8;margin-bottom:2px;'>R$ {fat_h:,.0f}{d_fat}</div>
                        <div style='background:#F1F5F9;border-radius:99px;height:6px;overflow:hidden;'>
                          <div style='height:6px;border-radius:99px;background:#7C3AED;width:{pct}%;'></div>
                        </div>
                      </div>
                      <span style='color:{"#16A34A" if luc_h >= 0 else "#DC2626"};font-weight:700;'>R$ {luc_h:,.0f}{d_luc}</span>
                      <span style='text-align:right;color:{"#16A34A" if mar_h >= 15 else "#64748B"};font-weight:700;'>{mar_h:.1f}%{d_mar}</span>
                    </div>""", unsafe_allow_html=True)

                    # ── Gráfico de linhas: Faturamento vs Lucro (duplo eixo) ──
                    st.markdown("<div style='height:16px;'></div>", unsafe_allow_html=True)
                    _meses_pt = ["","Jan","Fev","Mar","Abr","Mai","Jun","Jul","Ago","Set","Out","Nov","Dez"]
                    _df_hist = pd.DataFrame([{
                        "ano_mes":  f["ano_mes"],
                        "label":    f"{_meses_pt[int(f['ano_mes'][5:7])]}/{f['ano_mes'][2:4]}",
                        "Faturamento": float(f.get("faturamento_bruto", 0)),
                        "Resultado operacional":       resultado_operacional(f),
                    } for f in fechamentos])
                    _df_hist = _df_hist.sort_values("ano_mes")

                    _base = alt.Chart(_df_hist).encode(
                        x=alt.X("label:N", title=None, sort=list(_df_hist["label"]),
                                axis=alt.Axis(labelAngle=0, labelFontSize=10))
                    )
                    _l_fat = _base.mark_line(color="#7C3AED", strokeWidth=2.5, point=alt.OverlayMarkDef(filled=True, size=60, color="#7C3AED")).encode(
                        y=alt.Y("Faturamento:Q", title="Faturamento (R$)", axis=alt.Axis(titleColor="#7C3AED", labelColor="#7C3AED", format=",.0f")),
                        tooltip=[alt.Tooltip("label:N", title="Mês"), alt.Tooltip("Faturamento:Q", format=",.2f")]
                    )
                    _l_luc = _base.mark_line(color="#16A34A", strokeWidth=2.5, point=alt.OverlayMarkDef(filled=True, size=60, color="#16A34A")).encode(
                        y=alt.Y("Resultado operacional:Q", title="Resultado operacional (R$)", axis=alt.Axis(titleColor="#16A34A", labelColor="#16A34A", format=",.0f")),
                        tooltip=[alt.Tooltip("label:N", title="Mês"), alt.Tooltip("Resultado operacional:Q", format=",.2f")]
                    )
                    _chart = alt.layer(_l_fat, _l_luc).resolve_scale(y="independent").properties(height=220)
                    st.altair_chart(_chart, use_container_width=True)
                else:
                    st.info("Nenhum mês fechado ainda.")
                st.markdown('</div>', unsafe_allow_html=True)

            st.markdown(f"**💰 Posição financeira · {calendar.monthrange(ano, mes)[1]:02d}/{mes:02d}/{ano}**")
            mes_anterior = (_date(ano, mes, 1) - timedelta(days=1)).strftime("%Y-%m")
            anterior = fechamentos_map.get(mes_anterior, {})
            for col, label, campo in zip(st.columns(3), ("Caixa", "Estoque a custo", "Dívidas"),
                                        ("caixa_saldo", "estoque_valor", "dividas_saldo")):
                saldo, saldo_anterior = d.get(campo), anterior.get(campo)
                delta = (f"R$ {float(saldo) - float(saldo_anterior):+,.2f} vs. mês anterior"
                         if saldo is not None and saldo_anterior is not None else None)
                col.metric(label, f"R$ {float(saldo):,.2f}" if saldo is not None else "Não informado",
                           delta=delta, delta_color="inverse" if campo == "dividas_saldo" else "off")
            st.caption("Estoque: retrato a custo salvo no fechamento; não é o saldo atual. "
                       "Caixa e dívidas são saldos informados para o último dia do mês.")
            with st.expander("Editar despesas operacionais e posição financeira"):
                with st.form(f"financeiro_{ano_mes}"):
                    categorias = dict.fromkeys(CATEGORIAS_OPERACIONAIS, 0.0)
                    categorias.update(d.get("despesas_operacionais") or {})
                    despesas_editadas = {cat: st.number_input(cat + " (R$)", min_value=0.0,
                        value=float(valor or 0), step=0.01, format="%.2f") for cat, valor in categorias.items()}
                    caixa_informado = st.checkbox("Registrar saldo de caixa", value=d.get("caixa_saldo") is not None)
                    caixa_editado = st.number_input("Caixa disponível no fechamento (R$)", min_value=0.0,
                        value=float(d.get("caixa_saldo") or 0), step=0.01, format="%.2f")
                    dividas_informadas = st.checkbox("Registrar saldo de dívidas", value=d.get("dividas_saldo") is not None)
                    dividas_editadas = st.number_input("Saldo devedor no fechamento (R$)", min_value=0.0,
                        value=float(d.get("dividas_saldo") or 0), step=0.01, format="%.2f")
                    if st.form_submit_button("Salvar despesas e saldos", type="primary"):
                        try:
                            get_supabase().table("fechamentos_mensais").update({
                                "despesas_operacionais": despesas_editadas,
                                "caixa_saldo": caixa_editado if caixa_informado else None,
                                "dividas_saldo": dividas_editadas if dividas_informadas else None,
                            }).eq("user_id", str(user_id)).eq("ano_mes", ano_mes).execute()
                        except Exception as exc:
                            st.error(f"Não foi possível salvar. Execute a migração SQL e tente novamente: {exc}")
                        else:
                            st.rerun()

            # Botão reabrir
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("🔓 Reabrir e editar este fechamento", key="reabrir_fech"):
                st.session_state[f"financeiro_reaberto_{ano_mes}"] = {k: d.get(k) for k in ("despesas_operacionais", "caixa_saldo", "dividas_saldo")}
                del fechamentos_map[ano_mes]
                fechados_novos = [f for f in fechamentos if f["ano_mes"] != ano_mes]
                get_supabase().table("fechamentos_mensais")\
                    .delete().eq("user_id", str(user_id)).eq("ano_mes", ano_mes).execute()
                st.rerun()

        else:
            # ── Formulário de fechamento ──
            if st.session_state.get("fech_erro"):
                st.error(f"❌ Erro ao salvar: {st.session_state['fech_erro']}")
                st.info("💡 Verifique se a tabela 'fechamentos_mensais' foi criada no Supabase.")

            st.info(f"ℹ️ {nome_mes} {ano} ainda não foi fechado. Preencha os dados abaixo ou clique em **Fechar automaticamente** para importar do dashboard.")
            st.caption("Após fechar, use o painel abaixo do DRE para registrar despesas, caixa e dívidas. "
                       "No fechamento automático, o estoque usa as quantidades disponíveis atuais: "
                       "para meses antigos, confira o saldo e utilize o fechamento manual se necessário.")
            # Botão fechar automático
            if st.button("⚡ Fechar automaticamente (importar do dashboard)", type="primary", key="auto_fech"):
                # Buscar dados do período
                import zoneinfo as _zi
                _tz = _zi.ZoneInfo("America/Sao_Paulo")
                from datetime import datetime as _dtt
                import calendar as _cal
                _ultimo_dia = _cal.monthrange(ano, mes)[1]
                _df_from = f"{ano}-{mes:02d}-01T00:00:00.000-03:00"
                _df_to   = f"{ano}-{mes:02d}-{_ultimo_dia:02d}T23:59:59.000-03:00"

                with st.spinner("Buscando dados do período..."):
                    _headers_ml = {"Authorization": f"Bearer {token}"}

                    # ── QUERY 1: orders por date_created (coorte do mês) ──
                    _orders_dc = []
                    _offset, _limit = 0, 50
                    while True:
                        _r = requests.get(f"{ML_API_BASE}/orders/search",
                            headers=_headers_ml,
                            params={"seller": user_id,
                                    "order.date_created.from": _df_from,
                                    "order.date_created.to": _df_to,
                                    "sort": "date_desc",
                                    "offset": _offset, "limit": _limit},
                            timeout=30)
                        if _r.status_code != 200: break
                        _data = _r.json()
                        _res  = _data.get("results", [])
                        _orders_dc.extend(_res)
                        _offset += _limit
                        if _offset >= _data.get("paging", {}).get("total", 0) or not _res:
                            break

                    # ── QUERY 2: canceladas com date_closed no mês (fechadas tardiamente) ──
                    _orders_dcl = []
                    _offset, _limit = 0, 50
                    while True:
                        _r = requests.get(f"{ML_API_BASE}/orders/search",
                            headers=_headers_ml,
                            params={"seller": user_id,
                                    "order.date_closed.from": _df_from,
                                    "order.date_closed.to": _df_to,
                                    "order.status": "cancelled",
                                    "sort": "date_desc",
                                    "offset": _offset, "limit": _limit},
                            timeout=30)
                        if _r.status_code != 200: break
                        _data = _r.json()
                        _res  = _data.get("results", [])
                        _orders_dcl.extend(_res)
                        _offset += _limit
                        if _offset >= _data.get("paging", {}).get("total", 0) or not _res:
                            break

                    # ── Mesclar e deduplicar por order_id ──
                    _seen_ids   = set()
                    _all_orders = []
                    for o in _orders_dc + _orders_dcl:
                        oid = str(o.get("id"))
                        if oid in _seen_ids:
                            continue
                        _seen_ids.add(oid)
                        _all_orders.append(o)

                    if _all_orders:
                        _ship_ids = tuple(sorted({o.get("shipping",{}).get("id") for o in _all_orders if o.get("shipping",{}).get("id")}))
                        _tok_hash = token[-8:] if token else ""
                        _shipinfo = fetch_shipments_batch(_ship_ids, _tok_hash, token)
                        _fretes   = {sid: info.get("cost", 0.0) for sid, info in _shipinfo.items()}
                        _reimb    = get_orders_reembolsados(_all_orders)

                        _ids_dev = tuple(sorted(str(o.get("id")) for o in _all_orders
                            if o.get("status") == "cancelled" or str(o.get("id")) in _reimb))
                        _custos_dev = get_custos_devolucao(_ids_dev, _tok_hash, token)
                        _df_raw = parse_orders(_all_orders, _fretes, _reimb, _shipinfo,
                                               _custos_dev)
                        _df     = apply_costs_online(_df_raw, str(user_id))

                        _aprov  = _df[_df["Categoria"] == "aprovada"]
                        _cancel = _df[_df["Categoria"] == "cancelada"]
                        _devol  = _df[_df["Categoria"] == "devolvida"]

                        _fat        = _aprov["Receita Bruta"].sum()
                        _cancel_val = abs(_cancel["Receita Bruta"].sum())
                        _devol_val  = abs(_devol["Receita Bruta"].sum())
                        _tar        = _aprov["Taxas ML"].sum()
                        _frt        = _aprov["Frete"].sum()
                        _cst        = _aprov["Custo Total"].sum()
                        _imp        = _aprov["Imposto"].sum()

                        # Gasto com ADS (Product Ads) no período
                        _adv_id     = get_advertiser_id(token[-8:] if token else "", token)
                        _ads_from   = f"{ano}-{mes:02d}-01"
                        _ads_to     = f"{ano}-{mes:02d}-{_ultimo_dia:02d}"
                        _ads_cost   = fetch_ads_cost(_adv_id, token[-8:] if token else "", token, _ads_from, _ads_to)

                        _luc        = _aprov["Lucro"].sum() + _devol["Lucro"].sum() - _ads_cost
                        _mar        = (_luc / _fat * 100) if _fat > 0 else 0
                        _ped        = len(_aprov)
                        _can_n      = len(_cancel)
                        _dev_n      = len(_devol)
                        _tick       = _fat / _ped if _ped else 0
                        _cdf        = load_custos(str(user_id))
                        _est        = sum(float(r.get("qtd_disponivel",0)) * float(r.get("custo_produto",0))
                                        for _, r in _cdf.iterrows() if float(r.get("qtd_disponivel",0)) > 0) if not _cdf.empty else 0

                        _saved = save_fechamento(str(user_id), {
                            "ano_mes": ano_mes,
                            "faturamento_bruto": round(_fat, 2),
                            "devolucoes": round(_devol_val, 2),
                            "cancelamentos_valor": round(_cancel_val, 2),
                            "tarifas_ml": round(_tar, 2),
                            "frete_ml": round(_frt, 2),
                            "ads_cost": round(_ads_cost, 2),
                            "custo_produto": round(_cst, 2),
                            "impostos": round(_imp, 2),
                            "lucro_liquido": round(_luc, 2),
                            "margem": round(_mar, 2),
                            "pedidos": _ped,
                            "canceladas": _can_n,
                            "devolvidas": _dev_n,
                            "ticket_medio": round(_tick, 2),
                            "estoque_valor": round(_est, 2),
                            "fechado_em": _dtt.now(_tz).strftime("%Y-%m-%d %H:%M:%S"),
                        })
                        if _saved:
                            st.success(f"✅ {nome_mes} {ano} fechado! Aprovadas: {_ped} · Cancel: {_can_n} (R$ {_cancel_val:,.0f}) · Devol: {_dev_n} (R$ {_devol_val:,.0f}) · ADS: R$ {_ads_cost:,.0f}")
                            st.rerun()
                    else:
                        st.warning("Nenhuma venda encontrada no período.")

            st.markdown("<br>", unsafe_allow_html=True)
            st.markdown("**Ou preencha manualmente:**")

            with st.form(f"form_fech_{ano_mes}"):
                c1, c2, c3 = st.columns(3)
                with c1:
                    f_fat   = st.number_input("Faturamento bruto (R$)",  min_value=0.0, step=0.01, format="%.2f")
                    f_devol = st.number_input("Devoluções (R$)",          min_value=0.0, step=0.01, format="%.2f")
                    f_ped   = st.number_input("Pedidos aprovados",        min_value=0, step=1)
                with c2:
                    f_tar   = st.number_input("Tarifas ML (R$)",          min_value=0.0, step=0.01, format="%.2f")
                    f_frt   = st.number_input("Frete ML (R$)",            min_value=0.0, step=0.01, format="%.2f")
                    f_can   = st.number_input("Pedidos cancelados",       min_value=0, step=1)
                with c3:
                    f_cst   = st.number_input("Custo produto (R$)",       min_value=0.0, step=0.01, format="%.2f")
                    f_imp   = st.number_input("Impostos (R$)",            min_value=0.0, step=0.01, format="%.2f")
                    f_est   = st.number_input("Estoque a custo no fechamento (R$)",    min_value=0.0, step=0.01, format="%.2f")

                if st.form_submit_button("💾 Salvar fechamento", type="primary", use_container_width=True):
                    from datetime import datetime as _dtt2
                    import zoneinfo as _zi2
                    _tz2 = _zi2.ZoneInfo("America/Sao_Paulo")
                    _luc_m  = f_fat - f_devol - f_tar - f_frt - f_cst - f_imp
                    _mar_m  = (_luc_m / f_fat * 100) if f_fat > 0 else 0
                    _salvo_manual = save_fechamento(str(user_id), {
                        "ano_mes": ano_mes,
                        "faturamento_bruto": round(f_fat, 2),
                        "devolucoes": round(f_devol, 2),
                        "tarifas_ml": round(f_tar, 2),
                        "frete_ml": round(f_frt, 2),
                        "custo_produto": round(f_cst, 2),
                        "impostos": round(f_imp, 2),
                        "lucro_liquido": round(_luc_m, 2),
                        "margem": round(_mar_m, 2),
                        "pedidos": int(f_ped),
                        "canceladas": int(f_can),
                        "ticket_medio": round(f_fat / f_ped if f_ped else 0, 2),
                        "estoque_valor": round(f_est, 2),
                        "fechado_em": _dtt2.now(_tz2).strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    if _salvo_manual:
                        st.success(f"✅ {nome_mes} {ano} fechado!")
                        st.rerun()
                    else:
                        st.error("Não foi possível salvar o fechamento. Confira o banco e tente novamente.")

    # ══════════════════════════════════════════
    # ABA: SHOPEE
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "shopee":
        render_shopee(get_supabase(), user_id)

    # ══════════════════════════════════════════
    # ABA: PROMOÇÕES
    # ══════════════════════════════════════════
    elif st.session_state["aba_ativa"] == "promocoes":
        render_promocoes(str(user_id), token)


    # ============================================================
    # SIMULADOR DE FRETE MERCADO LIVRE
    # SUBSTITUIR SOMENTE A SEÇÃO ANTERIOR DE FRETE
    # Reutiliza a função get_token() do dashboard original
    # ============================================================

    import streamlit as st
    import requests

    st.divider()
    st.header("📦 Simulador de Frete Mercado Livre")

    st.caption(
        "Informe os dados do produto, consulte um anúncio existente "
        "ou simule o custo de frete com e sem categoria."
    )

    FRETE_API = "https://api.mercadolibre.com"


    def frete_api_get(endpoint, token, params=None):
        return requests.get(
            f"{FRETE_API}{endpoint}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            params=params,
            timeout=30,
        )


    def frete_extrair_custo(dados):
        if not isinstance(dados, dict):
            return None

        return (
            dados.get("coverage", {})
            .get("all_country", {})
            .get("list_cost")
        )


    def frete_mostrar_resultado(titulo, resposta):
        st.markdown(f"#### {titulo}")
        st.caption(f"HTTP {resposta.status_code}")

        try:
            dados = resposta.json()
        except ValueError:
            st.error("Resposta inválida da API.")
            st.code(resposta.text[:2000])
            return None

        if resposta.status_code != 200:
            st.error("Não foi possível calcular este cenário.")
            with st.expander("Detalhes do erro"):
                st.json(dados)
            return None

        custo = frete_extrair_custo(dados)

        if custo is not None:
            st.metric(
                "Frete estimado",
                f"R$ {float(custo):.2f}".replace(".", ",")
            )

            info = (
                dados.get("coverage", {})
                .get("all_country", {})
            )

            st.caption(
                f"Peso faturável: "
                f"{info.get('billable_weight', 'N/D')} g"
            )
        else:
            st.warning(
                "A API respondeu com sucesso, mas não retornou "
                "o campo list_cost."
            )

        with st.expander("Ver resposta completa da API"):
            st.json(dados)

        return custo


    # ------------------------------------------------------------
    # 1. AUTENTICAÇÃO
    # ------------------------------------------------------------

    token = get_token()

    if not token:
        st.error(
            "A conta do Mercado Livre não está autenticada. "
            "Faça login pelo dashboard antes de consultar."
        )
        st.stop()


    # ------------------------------------------------------------
    # 2. ESTADO DOS CAMPOS
    # ------------------------------------------------------------

    valores_iniciais = {
        "sim_frete_mlb": "",
        "sim_frete_preco": 255.00,
        "sim_frete_peso": 340,
        "sim_frete_altura": 9.0,
        "sim_frete_largura": 7.0,
        "sim_frete_comprimento": 13.0,
        "sim_frete_categoria": "",
        "sim_frete_tipo": "gold_special",
        "sim_frete_logistica": "drop_off",
        "sim_frete_modo": "me2",
        "sim_frete_gratis": True,
        "sim_frete_vendedor": str(
            st.session_state.get("user_id") or "3226004642"
        ),
    }

    for chave, valor in valores_iniciais.items():
        if chave not in st.session_state:
            st.session_state[chave] = valor


    # ------------------------------------------------------------
    # 3. BUSCAR DADOS DE UM ANÚNCIO
    # ------------------------------------------------------------

    st.subheader("1. Identificação do produto")

    st.text_input(
        "Código do anúncio (opcional)",
        placeholder="Ex.: MLB70040349",
        key="sim_frete_mlb",
    )

    if st.button(
        "📥 Buscar dados do anúncio",
        key="sim_frete_buscar",
    ):
        codigo = st.session_state["sim_frete_mlb"].strip().upper()

        if not codigo.startswith("MLB"):
            st.warning("Informe um código MLB válido.")

        else:
            try:
                resposta = frete_api_get(
                    f"/items/{codigo}",
                    token,
                )

                if resposta.status_code == 200:
                    item = resposta.json()
                    shipping = item.get("shipping") or {}

                    st.session_state["sim_frete_preco"] = float(
                        item.get("price") or 255
                    )

                    st.session_state["sim_frete_categoria"] = (
                        item.get("category_id") or ""
                    )

                    tipo = item.get("listing_type_id")

                    if tipo in ["gold_special", "gold_pro"]:
                        st.session_state["sim_frete_tipo"] = tipo

                    logistica = shipping.get("logistic_type")

                    if logistica in [
                        "drop_off",
                        "cross_docking",
                        "fulfillment",
                    ]:
                        st.session_state[
                            "sim_frete_logistica"
                        ] = logistica

                    st.session_state["sim_frete_gratis"] = bool(
                        shipping.get("free_shipping", True)
                    )

                    if item.get("seller_id"):
                        st.session_state["sim_frete_vendedor"] = str(
                            item["seller_id"]
                        )

                    st.success(
                        f"Dados carregados: {item.get('title', codigo)}"
                    )

                    st.info(
                        "Confira e ajuste o peso e as dimensões "
                        "manualmente. Esses valores não foram "
                        "extraídos do anúncio."
                    )

                else:
                    st.error(
                        f"Não foi possível consultar o anúncio. "
                        f"HTTP {resposta.status_code}"
                    )

                    with st.expander("Resposta da API"):
                        st.code(resposta.text[:2000])

            except requests.RequestException as erro:
                st.error(f"Erro de conexão: {erro}")


    # ------------------------------------------------------------
    # 4. CAMPOS EDITÁVEIS
    # ------------------------------------------------------------

    st.subheader("2. Dados para simulação")

    col1, col2 = st.columns(2)

    with col1:
        st.number_input(
            "Preço de venda (R$)",
            min_value=0.01,
            step=1.00,
            format="%.2f",
            key="sim_frete_preco",
        )

        st.number_input(
            "Peso embalado (gramas)",
            min_value=1,
            step=10,
            key="sim_frete_peso",
        )

        st.number_input(
            "Altura (cm)",
            min_value=0.1,
            step=0.5,
            key="sim_frete_altura",
        )

        st.number_input(
            "Largura (cm)",
            min_value=0.1,
            step=0.5,
            key="sim_frete_largura",
        )

    with col2:
        st.number_input(
            "Comprimento (cm)",
            min_value=0.1,
            step=0.5,
            key="sim_frete_comprimento",
        )

        st.text_input(
            "ID da categoria (opcional)",
            placeholder="Ex.: MLB1234",
            key="sim_frete_categoria",
        )

        st.selectbox(
            "Tipo de anúncio",
            options=["gold_special", "gold_pro"],
            format_func=lambda x: {
                "gold_special": "Clássico",
                "gold_pro": "Premium",
            }[x],
            key="sim_frete_tipo",
        )

        st.selectbox(
            "Modalidade logística",
            options=[
                "drop_off",
                "cross_docking",
                "fulfillment",
            ],
            format_func=lambda x: {
                "drop_off": "Agência / Ponto de postagem",
                "cross_docking": "Coleta",
                "fulfillment": "Full",
            }[x],
            key="sim_frete_logistica",
        )

    st.text_input(
        "ID do vendedor",
        key="sim_frete_vendedor",
    )

    st.selectbox(
        "Modo de envio",
        options=["me2"],
        key="sim_frete_modo",
    )

    st.checkbox(
        "Anúncio com frete grátis",
        key="sim_frete_gratis",
    )

    comparar_categoria = st.checkbox(
        "Comparar custo com e sem categoria",
        value=True,
        key="sim_frete_comparar_categoria",
    )

    consultar_anuncio = st.checkbox(
        "Consultar também pelo código MLB",
        value=False,
        key="sim_frete_consultar_item",
    )


    # ------------------------------------------------------------
    # 5. SIMULAÇÃO
    # ------------------------------------------------------------

    st.divider()

    if st.button(
        "🔎 Calcular frete",
        type="primary",
        use_container_width=True,
        key="sim_frete_calcular",
    ):

        vendedor = st.session_state[
            "sim_frete_vendedor"
        ].strip()

        categoria = st.session_state[
            "sim_frete_categoria"
        ].strip().upper()

        codigo = st.session_state[
            "sim_frete_mlb"
        ].strip().upper()

        if not vendedor.isdigit():
            st.error("Informe um ID de vendedor numérico.")
            st.stop()

        def formatar_medida(valor):
            return f"{float(valor):g}"

        dimensoes = (
            f"{formatar_medida(st.session_state['sim_frete_altura'])}"
            f"x{formatar_medida(st.session_state['sim_frete_largura'])}"
            f"x{formatar_medida(st.session_state['sim_frete_comprimento'])}"
            f",{st.session_state['sim_frete_peso']}"
        )

        endpoint = (
            f"/users/{vendedor}/shipping_options/free"
        )

        params_base = {
            "dimensions": dimensoes,
            "item_price": st.session_state[
                "sim_frete_preco"
            ],
            "listing_type_id": st.session_state[
                "sim_frete_tipo"
            ],
            "mode": st.session_state[
                "sim_frete_modo"
            ],
            "condition": "new",
            "logistic_type": st.session_state[
                "sim_frete_logistica"
            ],
            "free_shipping": str(
                st.session_state["sim_frete_gratis"]
            ).lower(),
            "verbose": "true",
        }

        st.subheader("3. Resultado")

        st.caption(
            f"Dimensões enviadas: {dimensoes} | "
            f"Preço: R$ {st.session_state['sim_frete_preco']:.2f}"
        )

        try:
            with st.spinner("Consultando Mercado Livre..."):

                params_com_categoria = dict(params_base)

                if categoria:
                    params_com_categoria[
                        "category_id"
                    ] = categoria

                resposta_principal = frete_api_get(
                    endpoint,
                    token,
                    params_com_categoria,
                )

            custo_principal = frete_mostrar_resultado(
                "Simulação principal",
                resposta_principal,
            )

            if (
                comparar_categoria
                and categoria
            ):
                with st.spinner(
                    "Consultando cenário sem categoria..."
                ):
                    resposta_sem = frete_api_get(
                        endpoint,
                        token,
                        params_base,
                    )

                custo_sem = frete_mostrar_resultado(
                    "Comparação sem categoria",
                    resposta_sem,
                )

                if (
                    custo_principal is not None
                    and custo_sem is not None
                ):
                    diferenca = (
                        float(custo_principal)
                        - float(custo_sem)
                    )

                    st.divider()

                    if abs(diferenca) < 0.001:
                        st.success(
                            "A categoria não alterou o custo "
                            "nesta consulta."
                        )
                    else:
                        st.warning(
                            "Diferença ao informar a categoria: "
                            f"R$ {diferenca:+.2f}"
                        )

            if consultar_anuncio and codigo:
                with st.spinner(
                    "Consultando frete pelo anúncio..."
                ):
                    resposta_item = frete_api_get(
                        endpoint,
                        token,
                        {
                            "item_id": codigo,
                            "verbose": "true",
                        },
                    )

                frete_mostrar_resultado(
                    "Consulta pelo anúncio MLB",
                    resposta_item,
                )

        except requests.RequestException as erro:
            st.error(f"Erro ao consultar a API: {erro}")


    # ============================================================
    # FIM DA SEÇÃO DE FRETE
    # ============================================================
