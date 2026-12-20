#!/usr/bin/env python3
"""
Cartera — app personal de inversión.

El cálculo sale del ledger de operaciones (FIFO con FX histórico). Los precios
vienen de Yahoo y CoinGecko. Sin base de datos, sin nube.
"""
import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import portfolio as PF

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
STATIC = os.path.join(BASE, "static")
CACHE_TTL = int(os.environ.get("PRICE_TTL", "300"))

app = FastAPI(title="Cartera")
_cache = {"ts": 0, "payload": None, "price_ts": None}
_FORCE = {"on": False}   # el botón ↻ (force=1) salta también las cachés internas

COINGECKO = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
             "AVAX": "avalanche-2", "TAO": "bittensor", "ONDO": "ondo-finance",
             "BP": "backpack"}
CRYPTO = set(COINGECKO)


def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 cartera/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def yahoo_quote(symbol):
    """(precio, divisa, hora, cierre anterior)"""
    try:
        d = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d")
        meta = d["chart"]["result"][0]["meta"]
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        return (meta.get("regularMarketPrice"), meta.get("currency"),
                meta.get("regularMarketTime"), prev)
    except Exception:
        return None, None, None, None


def crypto_quotes(symbols):
    ids = [COINGECKO[s] for s in symbols if s in COINGECKO]
    if not ids:
        return {}
    try:
        d = _get("https://api.coingecko.com/api/v3/simple/price?ids=" + ",".join(ids) +
                 "&vs_currencies=eur,usd&include_24hr_change=true")
    except Exception:
        return {}
    return {s: {"eur": d[COINGECKO[s]]["eur"], "usd": d[COINGECKO[s]]["usd"],
                "chg": d[COINGECKO[s]].get("eur_24h_change")}
            for s in symbols if s in COINGECKO and COINGECKO[s] in d}


def dividends(symbols):
    """Dividendos por símbolo desde Yahoo: último pago y renta de los últimos 12 meses."""
    cache_path = os.path.join(DATA, "divs.json")
    cache = {} if _FORCE["on"] else (load_json("divs.json", {}) or {})
    if time.time() - cache.get("_ts", 0) > 86400:
        cache = {"_ts": time.time(), "data": {}}
    data = cache.get("data", {})
    faltan = [x for x in symbols if x not in data]
    for sym in faltan:
        try:
            d = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=2y&interval=1d&events=div")
            res = d["chart"]["result"][0]
            ev = res.get("events", {}).get("dividends", {})
            items = sorted(ev.values(), key=lambda x: x["date"])
            if not items:
                data[sym] = None
                continue
            hoy = time.time()
            ult12 = [x for x in items if hoy - x["date"] <= 366 * 86400]
            data[sym] = {
                "last_amount": items[-1]["amount"],
                "last_date": time.strftime("%Y-%m-%d", time.gmtime(items[-1]["date"])),
                "per_year": len(ult12) or len(items[-4:]),
                "ttm": round(sum(x["amount"] for x in ult12), 4) if ult12 else round(items[-1]["amount"] * 4, 4),
                "ccy": res["meta"].get("currency"),
                "hist": [{"date": time.strftime("%Y-%m-%d", time.gmtime(x["date"])),
                          "amount": x["amount"]} for x in items[-14:]],
            }
        except Exception:
            data[sym] = None
    cache["data"] = data
    try:
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    except Exception:
        pass
    return data


_YH = {"op": None, "crumb": None, "ts": 0}


def _yahoo_opener():
    """Sesión con cookie + crumb (necesaria para quoteSummary). Caduca cada 12 h."""
    import http.cookiejar
    import urllib.parse
    if _YH["op"] and time.time() - _YH["ts"] < 43200 and _YH["crumb"]:
        return _YH["op"], _YH["crumb"]
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")]
    try:
        op.open("https://fc.yahoo.com", timeout=12)
    except Exception:
        pass
    crumb = op.open("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=12).read().decode()
    _YH.update(op=op, crumb=urllib.parse.quote(crumb), ts=time.time())
    return op, _YH["crumb"]


def calendar_data(positions):
    """Próximos eventos: resultados, fecha ex-dividendo y pago de dividendo."""
    cache_path = os.path.join(DATA, "calendar.json")
    cache = {} if _FORCE["on"] else (load_json("calendar.json", {}) or {})
    if isinstance(cache.get("next"), list) and time.time() - cache.get("_ts", 0) < 43200:
        return {"next": cache["next"], "past": cache.get("past", [])}
    _old = cache.get("data") if isinstance(cache.get("data"), list) else None
    if _old is not None and time.time() - cache.get("_ts", 0) < 43200:
        return {"next": _old, "past": []}
    hoy = time.time()
    out = []
    try:
        op, crumb = _yahoo_opener()
    except Exception:
        return {"next": _old or [], "past": cache.get("past", [])}
    divs = dividends([p["symbol"] for p in positions]) or {}
    fx_eur = PF.fx_now() if hasattr(PF, "fx_now") else None
    if not fx_eur:
        try:
            d = _get("https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X?range=5d&interval=1d")
            fx_eur = d["chart"]["result"][0]["meta"].get("regularMarketPrice") or 1.1
        except Exception:
            fx_eur = 1.1

    vistos = set()
    past = []
    for p in positions:
        sym = p["symbol"]
        if sym in CRYPTO or sym in vistos:
            continue
        vistos.add(sym)
        try:
            import urllib.parse
            u = (f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
                 f"?modules=calendarEvents,summaryDetail&crumb={crumb}")
            d = json.load(op.open(u, timeout=12))
            r = d["quoteSummary"]["result"][0]
        except Exception:
            continue
        ce = r.get("calendarEvents", {}) or {}
        eds = (ce.get("earnings", {}) or {}).get("earningsDate") or []
        fechas = [x.get("fmt") for x in eds if x.get("fmt")]
        if fechas:
            est = len(fechas) > 1
            hoy_s0 = time.strftime("%Y-%m-%d", time.gmtime(hoy))
            fut = [f for f in fechas if f >= hoy_s0]
            if fut:
                out.append({"date": fut[0], "type": "earnings", "symbol": sym,
                            "estimated": est})
            pasadas = [f for f in fechas if f < hoy_s0]
            for f in pasadas[-1:]:
                past.append({"date": f, "type": "earnings", "symbol": sym, "estimated": False})
        info = divs.get(sym) or {}
        per_year = info.get("per_year") or 0
        per_share = info.get("last_amount") or 0
        ccy = info.get("ccy") or "USD"
        if per_year and per_share:
            qty_total = sum(x["qty"] for x in positions if x["symbol"] == sym)
            bruto = qty_total * per_share
            eur = bruto / fx_eur if ccy == "USD" else bruto
            neto = eur * (0.85 if ccy == "USD" else 0.81)
            # próxima fecha de pago: la que dé Yahoo si aún no pasó; si no, estimada por frecuencia
            exc = (ce.get("exDividendDate", {}) or {}).get("fmt")
            pay = (ce.get("dividendDate", {}) or {}).get("fmt")
            paso = 365 // per_year
            base = pay or info.get("last_date")
            if base:
                import datetime as _dt
                b = _dt.date.fromisoformat(base)
                while b < _dt.date.today():
                    b += _dt.timedelta(days=paso)
                if b > _dt.date.today():
                    out.append({"date": b.isoformat(), "type": "div_pay", "symbol": sym,
                                "amount_eur": round(neto, 2), "amount_gross_eur": round(eur, 2),
                                "per_share": per_share, "ccy": ccy, "qty": round(qty_total, 4),
                                "estimated": base != pay})
                if exc:
                    e = _dt.date.fromisoformat(exc)
                    while e < _dt.date.today():
                        e += _dt.timedelta(days=paso)
                    if e > _dt.date.today():
                        out.append({"date": e.isoformat(), "type": "div_ex", "symbol": sym,
                                    "estimated": True})
    # dividendos ya pagados (últimos 12 meses), con la cantidad actual -> aproximado
    hoy_s = time.strftime("%Y-%m-%d", time.gmtime(hoy))
    limite = time.strftime("%Y-%m-%d", time.gmtime(hoy - 365 * 86400))
    for p in positions:
        sym = p["symbol"]
        if sym in CRYPTO:
            continue
        info = divs.get(sym) or {}
        ccy = info.get("ccy") or "USD"
        qty_total = sum(x["qty"] for x in positions if x["symbol"] == sym)
        for h in (info.get("hist") or []):
            if h["date"] < limite or h["date"] >= hoy_s:
                continue
            bruto = qty_total * h["amount"]
            eur = bruto / fx_eur if ccy == "USD" else bruto
            neto = eur * (0.85 if ccy == "USD" else 0.81)
            past.append({"date": h["date"], "type": "div_paid", "symbol": sym,
                         "amount_eur": round(neto, 2), "amount_gross_eur": round(eur, 2),
                         "per_share": h["amount"], "ccy": ccy, "qty": round(qty_total, 4),
                         "estimated": True})
    # arrastrar el histórico guardado y quitar duplicados
    for x in (cache.get("past") or []):
        if x.get("date", "") < hoy_s:
            past.append(x)
    vistos_p = set()
    limpio = []
    for x in sorted(past, key=lambda y: y.get("date", ""), reverse=True):
        k = (x.get("date"), x.get("type"), x.get("symbol"))
        if k in vistos_p:
            continue
        vistos_p.add(k)
        limpio.append(x)
    past = [x for x in limpio if x.get("date", "") >= limite][:400]
    out.sort(key=lambda x: (x["date"], x["type"]))
    out = [e for e in out if e["date"] <= time.strftime("%Y-%m-%d", time.gmtime(hoy + 180 * 86400))]
    try:
        with open(cache_path, "w") as f:
            json.dump({"_ts": time.time(), "next": out, "past": past}, f)
    except Exception:
        pass
    return {"next": out, "past": past}


FNG_ES = {"Extreme Fear": "Miedo extremo", "Fear": "Miedo", "Neutral": "Neutral",
          "Greed": "Codicia", "Extreme Greed": "Codicia extrema"}


def fear_greed():
    """Fear & Greed cripto (Alternative.me), con histórico para la aguja y la comparativa."""
    cache = {} if _FORCE["on"] else (load_json("fng.json", {}) or {})
    if cache.get("value") is not None and time.time() - cache.get("_ts", 0) < 1800:
        return cache
    try:
        d = _get("https://api.alternative.me/fng/?limit=31")
        rows = d["data"]
        hist = [int(r["value"]) for r in reversed(rows)]  # antiguo -> nuevo
        v = int(rows[0]["value"])
        out = {"_ts": int(time.time()), "value": v, "hist": hist,
               "label": FNG_ES.get(rows[0]["value_classification"], rows[0]["value_classification"]),
               "ayer": int(rows[1]["value"]) if len(rows) > 1 else None,
               "semana": int(rows[7]["value"]) if len(rows) > 7 else None,
               "mes": int(rows[30]["value"]) if len(rows) > 30 else None}
    except Exception:
        return cache
    try:
        with open(os.path.join(DATA, "fng.json"), "w") as f:
            json.dump(out, f)
    except Exception:
        pass
    return out


def _ff_xml():
    """Alternativa en XML del mismo feed (el JSON devuelve 429 con frecuencia). No trae 'actual'."""
    import xml.etree.ElementTree as ET
    from datetime import datetime
    req = urllib.request.Request("https://nfs.faireconomy.media/ff_calendar_thisweek.xml",
                                 headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=25).read().decode("windows-1252", errors="ignore")
    root = ET.fromstring(raw)
    out = []
    for ev in root.findall("event"):
        def g(k):
            return (ev.findtext(k) or "").strip()
        d, t = g("date"), g("time")
        if not d:
            continue
        try:
            dt = datetime.strptime(d + " " + (t or "12:00am"), "%m-%d-%Y %I:%M%p")
            iso = dt.strftime("%Y-%m-%dT%H:%M:%S-05:00")
        except Exception:
            continue
        out.append({"t": g("title"), "ccy": g("country"), "date": iso,
                    "impact": g("impact") or "Low", "forecast": g("forecast"),
                    "previous": g("previous"), "actual": ""})
    return out


TV_IMP = {1: "High", 0: "Medium", -1: "Low"}


def _tv_calendar():
    """Calendario económico de TradingView (público): trae actual, previsto, anterior y país."""
    import urllib.request as _u
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    frm = (now - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000Z")
    to = (now + timedelta(days=8)).strftime("%Y-%m-%dT00:00:00.000Z")
    paises = "US,EU,GB,JP,CN,CH,CA,AU,NZ,DE,FR,IT,ES"
    url = (f"https://economic-calendar.tradingview.com/events?from={frm}&to={to}&countries={paises}")
    req = _u.Request(url, headers={"User-Agent": "Mozilla/5.0", "Origin": "https://www.tradingview.com",
                                   "Referer": "https://www.tradingview.com/"})
    d = json.load(_u.urlopen(req, timeout=25))
    out = []
    for e in d.get("result") or []:
        f = lambda k: ("" if e.get(k) is None else str(e.get(k)))
        out.append({"t": e.get("title"), "ccy": e.get("currency") or e.get("country"),
                    "pais": e.get("country") or "", "date": e.get("date"),
                    "impact": TV_IMP.get(e.get("importance"), "Low"),
                    "forecast": f("forecast"), "previous": f("previous"), "actual": f("actual")})
    return out


def econ_calendar():
    """Calendario económico semanal (ForexFactory, JSON público)."""
    cache = {} if _FORCE["on"] else (load_json("econ.json", {}) or {})
    if cache.get("events") and time.time() - cache.get("_ts", 0) < 600:
        return cache
    eventos = []
    try:
        eventos = _tv_calendar()
    except Exception:
        eventos = []
    if not eventos:
        try:
            eventos = _ff_xml()
        except Exception:
            eventos = []
    eventos.sort(key=lambda x: x["date"] or "")
    if not eventos:
        return cache  # no sobrescribir con una descarga fallida
    out = {"_ts": int(time.time()), "events": eventos}
    try:
        with open(os.path.join(DATA, "econ.json"), "w") as f:
            json.dump(out, f)
    except Exception:
        pass
    return out


def load_series(max_points=420, net=None, inv=None, cash=None):
    """Serie histórica reconstruida (hist.py) reducida para enviar al móvil."""
    d = load_json("series.json", None)
    if not d:
        return None
    pts = d.get("points") or []
    hoy = time.strftime("%Y-%m-%d")
    if pts and net and pts[-1]["d"] < hoy:
        pts.append({"d": hoy, "v": round(net, 2), "inv": round(inv or 0, 2),
                    "cash": round(cash or 0, 2), "twr": pts[-1].get("twr", 100.0)})
    elif pts and net:
        pts[-1].update({"v": round(net, 2), "inv": round(inv or 0, 2), "cash": round(cash or 0, 2)})
    if len(pts) > max_points:
        paso = len(pts) / max_points
        pts = [pts[int(i * paso)] for i in range(max_points - 1)] + [pts[-1]]
    return {"start": d.get("start"), "bench": d.get("bench") or {},
            "points": [{k: v for k, v in p.items()} for p in pts]}


def _mtime(name):
    try:
        return int(os.path.getmtime(os.path.join(DATA, name)))
    except Exception:
        return None


def load_json(name, default=None):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def has_ledger():
    """Hay datos si existe el ledger importado o apuntes metidos a mano."""
    return (os.path.exists(os.path.join(DATA, "ledger.json"))
            or os.path.exists(os.path.join(DATA, "manual.json")))


def ensure_ledger():
    """Crea un ledger vacío para poder empezar de cero con apuntes manuales."""
    p = os.path.join(DATA, "ledger.json")
    if not os.path.exists(p):
        try:
            os.makedirs(DATA, exist_ok=True)
            with open(p, "w") as f:
                json.dump({"exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "accounts": {}, "activities": []}, f)
        except Exception:
            pass


def refresh_cash_if_stale():
    """Si hay credenciales guardadas y la caja tiene más de 6 h, la refresca."""
    src = load_json("source.json")
    if not src or not src.get("url"):
        return
    p = os.path.join(DATA, "cash.json")
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < 6 * 3600:
        return
    try:
        PF.refresh_cash(src["url"], src.get("token", ""))
    except Exception:
        pass


def empty_payload():
    """Payload con todo a cero: el que se ve antes de meter nada."""
    year = time.strftime("%Y")
    f, e = fear_greed(), econ_calendar()
    sy = load_json("sync.json", {}) or {}
    return {
        "ts": int(time.time()), "empty": True, "price_ts": None, "fx_eur_usd": None,
        "totals": {"value_eur": 0.0, "cost_eur": 0.0, "pnl_eur": 0.0, "pnl_pct": 0.0,
                   "cash_eur": 0.0, "net_eur": 0.0, "invested_pct": 0.0},
        "day": {"eur": 0.0, "pct": 0.0},
        "positions": [], "cash": [], "by_account": [], "by_class": [], "by_ccy": [],
        "plan": {"goal": 0, "sectors": [], "zones": [], "pending": 0},
        "movs": [], "accounts_list": [], "symbols_list": [],
        "dividends": {"rows": [], "annual_eur": 0.0},
        "calendar": [], "calendar_past": [], "series": None, "detail": {},
        "sync": sy, "can_sync": False,
        "updated": {"prices": None, "fng": f.get("_ts"), "econ": e.get("_ts"), "calendar": None,
                    "divs": None, "ledger": None, "series": None, "sync": sy.get("ts")},
        "fng": f, "econ": e, "history": [],
        "fiscal": {"year": year, "realized": 0.0, "rents": 0.0, "prev": {}, "base": 0.0,
                   "cuota": 0.0, "perdidas": {"importe": 0.0, "caduca": str(int(year) + 4)},
                   "sin_coste": []},
    }


def build_payload():
    if not has_ledger():
        return empty_payload()
    port = PF.build()
    refresh_cash_if_stale()
    plan = load_json("plan.json") or {"total_goal": 0, "zones": []}
    meta = {(m["symbol"]): m for m in (load_json("positions.json", {}) or {}).get("positions", [])}
    manual = load_json("manual_prices.json", {}) or {}

    syms = set(port["positions"]) | {z["symbol"] for z in plan["zones"]}
    fx, _, _, _ = yahoo_quote("EURUSD=X")
    fx = fx or 1.08

    crypto = crypto_quotes({s for s in syms if s in COINGECKO})
    stocks = [s for s in syms if s not in CRYPTO]
    with ThreadPoolExecutor(max_workers=10) as ex:
        q = dict(zip(stocks, ex.map(yahoo_quote, stocks)))

    prices, price_ts = {}, None
    for s in syms:
        if s in crypto:
            ch = crypto[s].get("chg")
            prev = crypto[s]["eur"] / (1 + ch / 100) if ch is not None else None
            prices[s] = (crypto[s]["eur"], "EUR", None, prev)
        elif s in manual:
            prices[s] = (manual[s], "EUR", None, None)
        elif s in q and q[s][0]:
            prices[s] = q[s]
            price_ts = max(price_ts or 0, q[s][2] or 0)

    rows = []
    for sym, p in port["positions"].items():
        m = meta.get(sym, {})
        px, ccy, _, prev = prices.get(sym, (None, m.get("quote_ccy", "EUR"), None, None))
        value = px * p["qty"] / (fx if ccy == "USD" else 1) if px else None
        cost = p["cost_eur"]
        pnl = value - cost if value is not None else None
        rows.append({
            "symbol": sym, "name": m.get("name", sym),
            "type": "crypto" if sym in CRYPTO else m.get("type", "stock"),
            "qty": p["qty"], "price": px, "ccy": ccy,
            "value_eur": round(value, 2) if value is not None else None,
            "cost_eur": round(cost, 2),
            "pnl_eur": round(pnl, 2) if pnl is not None else None,
            "pnl_pct": round(pnl / cost * 100, 2) if pnl else None,
            "day_eur": round((px - prev) * p["qty"] / (fx if ccy == "USD" else 1), 2) if (px and prev) else None,
            "day_pct": round((px / prev - 1) * 100, 2) if (px and prev) else None,
            "accounts": p["accounts"],
            "account": max(p["accounts"], key=p["accounts"].get) if p["accounts"] else "",
        })
    total = sum(r["value_eur"] or 0 for r in rows)
    total_cost = sum(r["cost_eur"] or 0 for r in rows)
    for r in rows:
        r["weight"] = round((r["value_eur"] or 0) / total * 100, 1) if total else 0
    rows.sort(key=lambda r: -(r["value_eur"] or 0))

    cash = (load_json("cash.json", {}) or {}).get("accounts", [])
    for c in cash:
        c["account"] = PF.ALIAS_CUENTA.get(c["account"], c["account"])
    if not cash:
        # sin cash.json: la liquidez sale del propio ledger (todo se guarda en EUR)
        cash = [{"account": k, "ccy": "EUR", "amount": round(v, 2), "eur": round(v, 2)}
                for k, v in port.get("cash_derived", {}).items() if abs(v) > 0.01]
        cash.sort(key=lambda c: -c["eur"])
    cash_eur = sum(c["eur"] for c in cash)

    # patrimonio por cuenta
    by_acc = {}
    for c in cash:
        by_acc[c["account"]] = by_acc.get(c["account"], 0) + c["eur"]
    for r in rows:
        for acc, qy in r["accounts"].items():
            share = qy / r["qty"] if r["qty"] else 0
            by_acc[acc] = by_acc.get(acc, 0) + (r["value_eur"] or 0) * share
    by_account = sorted(({"name": k, "value_eur": round(v, 2)} for k, v in by_acc.items()),
                        key=lambda x: -x["value_eur"])

    # por clase
    cls = {}
    for r in rows:
        k = {"crypto": "Cripto", "etf": "ETF", "fund": "Fondos"}.get(r["type"], "Acciones")
        cls[k] = cls.get(k, 0) + (r["value_eur"] or 0)
    cls["Liquidez"] = cash_eur
    by_class = [{"name": k, "value_eur": round(v, 2)} for k, v in
                sorted(cls.items(), key=lambda x: -x[1])]

    # por divisa
    usd = sum(r["value_eur"] for r in rows if r["ccy"] == "USD" and r["value_eur"])
    usd += sum(c["eur"] for c in cash if c["ccy"] == "USD")
    net = total + cash_eur
    by_ccy = [{"name": "EUR", "value_eur": round(net - usd, 2)},
              {"name": "USD", "value_eur": round(usd, 2)}]

    # plan
    sym_sector = {}
    for z in plan["zones"]:
        sym_sector[z["symbol"]] = z["sector"]
    sec = {}
    for z in plan["zones"]:
        s = sec.setdefault(z["sector"], {"sector": z["sector"], "goal": 0, "real": 0, "zones": []})
        s["goal"] += z["amount"]
    for r in rows:
        sname = sym_sector.get(r["symbol"])
        if sname and sname in sec:
            sec[sname]["real"] += r["value_eur"] or 0
    zones = []
    for z in plan["zones"]:
        px = prices.get(z["symbol"], (None,))[0]
        band, dist, inside = z.get("band"), None, False
        if band and px:
            lo, hi = band
            if px <= hi:
                inside, dist = True, 0.0
            else:
                dist = round((px / hi - 1) * 100, 1)
        zz = {**z, "price": px, "dist_pct": dist, "inside": inside}
        zones.append(zz)
        if z["sector"] in sec:
            sec[z["sector"]]["zones"].append(zz)
    sectors = []
    for s in sec.values():
        s["real"] = round(s["real"], 2)
        s["dev_pct"] = round((s["real"] - s["goal"]) / s["goal"] * 100, 1) if s["goal"] else None
        sectors.append(s)
    sectors.sort(key=lambda s: -s["goal"])

    # fiscal
    def cuota_ahorro(base):
        """Cuota estimada de la base del ahorro (tramos 19/21/23/27/28 %); no resta retenciones ya pagadas."""
        if base <= 0:
            return 0.0
        tramos = [(6000, .19), (50000, .21), (200000, .23), (300000, .27), (float("inf"), .28)]
        c, prev = 0.0, 0.0
        for lim, t in tramos:
            if base > prev:
                c += (min(base, lim) - prev) * t
                prev = lim
            else:
                break
        return c

    year = time.strftime("%Y")
    realized = port["realized_year"]
    rents = port["rentas_year"]
    base_ahorro = (port.get("spot_ganado", {}).get(year, 0.0) + port.get("spot_perdido", {}).get(year, 0.0)
                   + port.get("fut_ganado", {}).get(year, 0.0) + port.get("fut_perdido", {}).get(year, 0.0)
                   + rents.get(year, 0.0))

    # dividendos de las posiciones de acciones
    divs = dividends([r["symbol"] for r in rows if r["type"] != "crypto"])
    div_rows, div_total = [], 0.0
    for r in rows:
        if r["type"] == "crypto":
            continue  # un token no reparte dividendos (BP colisiona con British Petroleum en Yahoo)
        d = divs.get(r["symbol"])
        if not d:
            continue
        anual = d["ttm"] * r["qty"]
        if d["ccy"] == "USD":
            anual /= fx
        div_total += anual
        div_rows.append({"symbol": r["symbol"], "per_share": d["last_amount"],
                         "last_date": d["last_date"], "per_year": d["per_year"],
                         "annual_eur": round(anual, 2), "ccy": d["ccy"]})
    div_rows.sort(key=lambda x: -x["annual_eur"])

    movs = port["movs"]
    for m in movs:
        m["value_eur"] = m["amount_eur"]

    # detalle por símbolo para el desplegable de la tabla de posiciones
    real_sym = port.get("realized") or {}
    detail = {}
    for m in movs:
        sym = m.get("symbol")
        if not sym:
            continue
        d = detail.setdefault(sym, {"first_buy": None, "last_op": None, "div_eur": 0.0})
        dia = (m.get("date") or "")[:10]
        if m["type"] in ("BUY", "TRANSFER_IN") and (not d["first_buy"] or dia < d["first_buy"]):
            d["first_buy"] = dia
        if dia > (d["last_op"] or ""):
            d["last_op"] = dia
        if m["type"] == "DIVIDEND":
            d["div_eur"] += m.get("amount_eur") or 0.0
    for sym, d in detail.items():
        d["realized"] = round(real_sym.get(sym, 0.0), 2)

    _cal = calendar_data(rows)
    return {
        "ts": int(time.time()),
        "price_ts": price_ts,
        "fx_eur_usd": round(fx, 4),
        "totals": {
            "value_eur": round(total, 2), "cost_eur": round(total_cost, 2),
            "pnl_eur": round(total - total_cost, 2),
            "pnl_pct": round((total - total_cost) / total_cost * 100, 2) if total_cost else 0,
            "cash_eur": round(cash_eur, 2), "net_eur": round(net, 2),
            "invested_pct": round(total / net * 100, 1) if net else 0,
        },
        "positions": rows, "cash": cash,
        "by_account": by_account, "by_class": by_class, "by_ccy": by_ccy,
        "plan": {"goal": plan["total_goal"], "sectors": sectors,
                 "zones": zones,
                 "pending": round(sum(z["amount"] for z in zones if z["state"] == "pendiente"), 2)},
        "movs": movs,
        "accounts_list": sorted({r["account"] for r in rows} | {c["account"] for c in cash}),
        "symbols_list": sorted({r["symbol"] for r in rows} | {z["symbol"] for z in plan["zones"]}),
        "dividends": {"rows": div_rows, "annual_eur": round(div_total, 2)},
        "calendar": _cal["next"], "calendar_past": _cal["past"],
        "series": load_series(420, net, total, cash_eur),
        "sync": load_json("sync.json", {}) or {},
        "can_sync": bool((load_json("source.json", {}) or {}).get("url")),
        "updated": {
            "prices": price_ts,
            "fng": (load_json("fng.json", {}) or {}).get("_ts"),
            "econ": (load_json("econ.json", {}) or {}).get("_ts"),
            "calendar": (load_json("calendar.json", {}) or {}).get("_ts"),
            "divs": (load_json("divs.json", {}) or {}).get("_ts"),
            "ledger": _mtime("ledger.json"),
            "series": _mtime("series.json"),
            "sync": (load_json("sync.json", {}) or {}).get("ts"),
        },
        "day": {"eur": round(sum(r.get("day_eur") or 0 for r in rows), 2),
                "pct": round(sum(r.get("day_eur") or 0 for r in rows) / (net - sum(r.get("day_eur") or 0 for r in rows)) * 100, 2) if net else 0},
        "detail": detail,
        "fng": fear_greed(),
        "econ": econ_calendar(),
        "history": save_snapshot(net, total, cash_eur, total_cost),
        "fiscal": {"year": year, "futuros_cuentas": sorted(PF.futuros_cuentas()),
                   "realized": round(realized.get(year, 0), 2),
                   "rents": round(rents.get(year, 0), 2),
                   "ventas_pos": round(port.get("spot_ganado", {}).get(year, 0), 2),
                   "ventas_neg": round(port.get("spot_perdido", {}).get(year, 0), 2),
                   "spot": {"ganado": round(port.get("spot_ganado", {}).get(year, 0), 2),
                             "perdido": round(port.get("spot_perdido", {}).get(year, 0), 2),
                             "neto": round(port.get("spot_ganado", {}).get(year, 0)
                                           + port.get("spot_perdido", {}).get(year, 0), 2)},
                   "futuros": {"ganado": round(port.get("fut_ganado", {}).get(year, 0), 2),
                               "perdido": round(port.get("fut_perdido", {}).get(year, 0), 2),
                               "neto": round(port.get("fut_ganado", {}).get(year, 0)
                                             + port.get("fut_perdido", {}).get(year, 0), 2)},
                   "total": round(port.get("spot_ganado", {}).get(year, 0)
                                  + port.get("spot_perdido", {}).get(year, 0)
                                  + port.get("fut_ganado", {}).get(year, 0)
                                  + port.get("fut_perdido", {}).get(year, 0)
                                  + rents.get(year, 0), 2),
                   "prev": {k: round(v, 2) for k, v in realized.items() if k != year},
                   "base": round(base_ahorro, 2),
                   "cuota": round(cuota_ahorro(base_ahorro), 2),
                   "perdidas": {"importe": round(max(0.0, -base_ahorro), 2),
                                "caduca": str(int(year) + 4)},
                   "ventas": sorted([v for v in port.get("ventas", []) if (v.get("date") or "")[:4] == year],
                                     key=lambda x: x["resultado"]),
                   "sin_coste": port["sin_coste"]},
    }


HIST = os.path.join(DATA, "history.json")


def save_snapshot(net, value, cash, cost):
    hoy = time.strftime("%Y-%m-%d")
    try:
        hist = json.load(open(HIST)) if os.path.exists(HIST) else []
    except Exception:
        hist = []
    fila = {"date": hoy, "net": round(net, 2), "value": round(value, 2),
            "cash": round(cash, 2), "cost": round(cost, 2)}
    if hist and hist[-1].get("date") == hoy:
        hist[-1] = fila
    else:
        hist.append(fila)
    try:
        with open(HIST, "w") as f:
            json.dump(hist[-1500:], f)
    except Exception:
        pass
    return hist[-1500:]


@app.get("/api/data")
def api_data(force: int = 0):
    now = time.time()
    if not force and _cache["payload"] and now - _cache["ts"] < CACHE_TTL:
        return JSONResponse(_cache["payload"])
    _FORCE["on"] = bool(force)
    try:
        payload = build_payload()
    finally:
        _FORCE["on"] = False
    _cache.update(ts=now, payload=payload)
    return JSONResponse(payload)


@app.post("/api/setup")
async def api_setup(req: dict):
    url = (req.get("url") or "").strip()
    token = (req.get("token") or "").strip()
    if not url.startswith("http"):
        return JSONResponse({"ok": False, "error": "URL no válida"}, status_code=400)
    try:
        n = PF.wf_export(url, token)
    except Exception as exc:
        save_sync(False, 0, str(exc))
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    save_sync(True, n)
    _cache.update(ts=0, payload=None)
    return {"ok": True, "activities": n}


SIGNO_CASH = {"BUY": -1, "SELL": 1, "DEPOSIT": 1, "WITHDRAWAL": -1, "FEE": -1,
              "DIVIDEND": 1, "INTEREST": 1, "CREDIT": 1, "TAX": -1,
              "TRANSFER_IN": 1, "TRANSFER_OUT": -1}


def adjust_cash(account, tipo, amount_eur, mult=1):
    """Suma (o revierte) un apunte al saldo de la cuenta en cash.json."""
    doc = load_json("cash.json", {}) or {}
    accs = doc.get("accounts") or []
    if not accs:
        return False
    signo = SIGNO_CASH.get(tipo)
    if signo is None:
        return False
    delta = signo * float(amount_eur or 0.0) * mult
    for c in accs:
        nombre = PF.ALIAS_CUENTA.get(c.get("account"), c.get("account"))
        if c.get("account") == account or nombre == account:
            c["eur"] = round((c.get("eur") or 0.0) + delta, 2)
            if (c.get("ccy") or "EUR") == "EUR":
                c["amount"] = round(c["eur"], 2)
    doc["accounts"] = accs
    try:
        with open(os.path.join(DATA, "cash.json"), "w") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
    except Exception:
        return False
    return True


def save_sync(ok, n=0, error=""):
    """Deja constancia de la última sincronización con Wealthfolio (para verlo en la app)."""
    try:
        with open(os.path.join(DATA, "sync.json"), "w") as f:
            json.dump({"ts": int(time.time()), "ok": bool(ok), "activities": int(n or 0),
                       "error": (error or "")[:300]}, f)
    except Exception:
        pass


@app.post("/api/reimport")
def api_reimport():
    """Reimporta el histórico con las credenciales ya guardadas en data/source.json."""
    src = load_json("source.json", {}) or {}
    url, token = src.get("url"), src.get("token")
    if not url or not token:
        return JSONResponse({"ok": False, "error": "Sin credenciales guardadas"}, status_code=400)
    try:
        n = PF.wf_export(url, token)
    except Exception as exc:
        save_sync(False, 0, str(exc))
        return JSONResponse({"ok": False, "error": str(exc)[:300]}, status_code=502)
    save_sync(True, n)
    _cache.update(ts=0, payload=None)
    # la serie histórica se recalcula en segundo plano (descarga precios de Yahoo)
    threading.Thread(target=_regen_series, daemon=True).start()
    return {"ok": True, "activities": n, "series": "recalculando"}


def _regen_series():
    try:
        import hist
        hist.main()
    except Exception:
        pass


@app.post("/api/plan")
async def api_plan(req: dict):
    if not isinstance(req, dict) or "zones" not in req:
        return JSONResponse({"ok": False, "error": "plan.json sin 'zones'"}, status_code=400)
    with open(os.path.join(DATA, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False, indent=1)
    _cache.update(ts=0, payload=None)
    return {"ok": True, "zones": len(req["zones"])}


TIPOS_OK = {"BUY", "SELL", "DIVIDEND", "DEPOSIT", "WITHDRAWAL", "FEE", "INTEREST", "CREDIT"}


@app.post("/api/activity")
async def api_activity(req: dict):
    t = (req.get("type") or "").upper()
    if t not in TIPOS_OK:
        return JSONResponse({"ok": False, "error": "tipo no válido"}, status_code=400)
    try:
        fecha = (req.get("date") or "").strip()
        time.strptime(fecha, "%Y-%m-%d")
    except Exception:
        return JSONResponse({"ok": False, "error": "fecha no válida (YYYY-MM-DD)"}, status_code=400)
    cuenta = (req.get("account") or "").strip()
    if not cuenta:
        return JSONResponse({"ok": False, "error": "falta la cuenta"}, status_code=400)
    ccy = (req.get("currency") or "EUR").upper()
    q = req.get("qty")
    px = req.get("price")
    amount = req.get("amount")
    fee = float(req.get("fee") or 0)
    if t in ("BUY", "SELL"):
        try:
            q = float(q); px = float(px)
        except Exception:
            return JSONResponse({"ok": False, "error": "cantidad y precio son obligatorios"}, status_code=400)
        if q <= 0 or px < 0:
            return JSONResponse({"ok": False, "error": "cantidad o precio fuera de rango"}, status_code=400)
        amount = round(q * px, 6)
    else:
        try:
            amount = float(amount)
        except Exception:
            return JSONResponse({"ok": False, "error": "importe obligatorio"}, status_code=400)
        q = px = None
    act = {"date": fecha, "type": t, "symbol": (req.get("symbol") or "").upper().strip() or None,
           "qty": q, "unitPrice": px, "amount": amount, "fee": fee or None,
           "currency": ccy, "account": cuenta, "notes": (req.get("notes") or "").strip() or None}
    ensure_ledger()
    saved = PF.add_manual(act)
    try:
        amt_eur = amount
        if ccy != "EUR":
            f, _, _, _ = yahoo_quote("EURUSD=X")
            amt_eur = amount / (f or 1.08)
        adjust_cash(cuenta, t, amt_eur)
    except Exception:
        pass
    _cache.update(ts=0, payload=None)
    return {"ok": True, "activity": saved}


@app.delete("/api/activity/{act_id}")
def api_activity_del(act_id: str):
    prev = None
    try:
        for a in (load_json("manual.json", {}) or {}).get("activities", []):
            if a.get("id") == act_id:
                prev = a
                break
    except Exception:
        pass
    ok = PF.del_manual(act_id)
    if ok and prev:
        try:
            amt = float(prev.get("amount") or 0)
            if (prev.get("currency") or "EUR").upper() != "EUR":
                f, _, _, _ = yahoo_quote("EURUSD=X")
                amt = amt / (f or 1.08)
            adjust_cash(prev.get("account") or "", prev.get("type") or "", amt, mult=-1)
        except Exception:
            pass
    _cache.update(ts=0, payload=None)
    return {"ok": ok}


@app.post("/api/cash")
async def api_cash(req: dict):
    accs = req.get("accounts") or []
    if not isinstance(accs, list) or not accs:
        return JSONResponse({"ok": False, "error": "sin cuentas"}, status_code=400)
    f, _, _, _ = yahoo_quote("EURUSD=X")
    f = f or 1.08
    out = []
    for a in accs:
        try:
            name = (a.get("account") or "").strip()
            amt = float(a.get("amount"))
        except Exception:
            continue
        if not name:
            continue
        ccy = (a.get("ccy") or "EUR").upper()
        out.append({"account": name, "ccy": ccy, "amount": round(amt, 2),
                    "eur": round(amt if ccy == "EUR" else amt / f, 2)})
    if not out:
        return JSONResponse({"ok": False, "error": "nada que guardar"}, status_code=400)
    with open(os.path.join(DATA, "cash.json"), "w") as fh:
        json.dump({"accounts": out, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh,
                  ensure_ascii=False, indent=1)
    _cache.update(ts=0, payload=None)
    return {"ok": True, "accounts": len(out)}


@app.post("/api/disconnect")
async def api_disconnect():
    """Desconecta la importación de Wealthfolio (modo autónomo)."""
    p = os.path.join(DATA, "source.json")
    try:
        if os.path.exists(p):
            os.remove(p)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)
    _cache.update(ts=0, payload=None)
    return {"ok": True}


@app.get("/api/config")
def api_config_get():
    return load_json("config.json", {}) or {}


@app.post("/api/config")
async def api_config(req: dict):
    with open(os.path.join(DATA, "config.json"), "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False, indent=1)
    _cache.update(ts=0, payload=None)
    return {"ok": True}


@app.get("/api/health")
def health():
    return {"ok": True, "ts": int(time.time())}


@app.get("/")
def index():
    # sin caché: cada versión nueva se ve al recargar
    return FileResponse(os.path.join(STATIC, "index.html"),
                        headers={"Cache-Control": "no-cache, must-revalidate"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "5099")))
