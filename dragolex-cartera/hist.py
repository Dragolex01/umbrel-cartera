#!/usr/bin/env python3
"""Reconstruye la serie histórica del patrimonio desde el ledger.

Salida: data/series.json
  {"start": "YYYY-MM-DD", "points": [{"d","v","cash","inv","twr","sp500","ixic","msci"}],
   "bench": {"^GSPC": ...}}

Valor diario = posiciones valoradas a cierre (Yahoo, convertidas a EUR) + caja.
TWR: se neutralizan los flujos de caja del día (aportaciones/retiradas).
"""
import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")

YAHOO_CRYPTO = ["BTC", "ETH", "SOL", "AVAX", "ONDO", "TAO"]
Y_HACK = {"TAO": "TAO22974-USD"}
BENCH = {"sp500": "^GSPC", "ixic": "^IXIC", "msci": "IWDA.AS"}

# símbolos cuyo precio no está en Yahoo: precio fijo en EUR
PRECIO_FIJO = {"BP": ("EUR", 0.5235)}
# el ticker existe en Yahoo pero es otro activo (NXT = Nextracker en Yahoo, NXT en el
# ledger = Nueva Expresión Textil en BME Growth) -> se valora al precio del propio apunte
FORZAR_LEDGER = {"NXT"}

CASH_IN = {"DEPOSIT", "INTEREST", "CREDIT", "DIVIDEND"}
CASH_OUT = {"WITHDRAWAL", "FEE", "TAX"}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def yh_series(sym):
    """Devuelve {fecha: cierre} en su divisa y la divisa."""
    try:
        return _yh_series(sym)
    except Exception:
        return {}, None


def _yh_series(sym):
    tick = Y_HACK.get(sym, sym)
    if sym in YAHOO_CRYPTO:
        tick = f"{tick}-USD"
    d = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{tick}?range=5y&interval=1d")
    r = d["chart"]["result"][0]
    ccy = (r["meta"].get("currency") or "USD")
    q = r["indicators"]["quote"][0]["close"]
    out = {}
    for t, c in zip(r["timestamp"], q):
        if c:
            out[date.fromtimestamp(t).isoformat()] = c
    return out, ccy


def load_list(name):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return []
    d = json.load(open(p))
    return d["activities"] if isinstance(d, dict) and "activities" in d else d


def main():
    acts = load_list("ledger.json") + load_list("manual.json")
    acts = [a for a in acts if a.get("date")]
    acts.sort(key=lambda a: a["date"])
    cash_now = sum(a["eur"] for a in json.load(open(os.path.join(DATA, "cash.json")))["accounts"])
    start = acts[0]["date"][:10]
    hoy = time.strftime("%Y-%m-%d")

    # --- cantidades y caja día a día ---
    syms = sorted({a["symbol"] for a in acts if a.get("symbol") and a.get("type") in
                   ("BUY", "SELL", "TRANSFER_IN", "TRANSFER_OUT")})
    # --- precios ---
    px, missing = {}, []
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda s: (s, yh_series(s)) if s else (s, None), syms))
    for s, r in res:
        if r and r[0]:
            px[s] = r
        else:
            missing.append(s)
    fxs, _ = yh_series("EURUSD=X")

    def fx_on(d):
        for i in range(0, 10):
            k = (date.fromisoformat(d) - timedelta(days=i)).isoformat()
            if k in fxs:
                return fxs[k]
        return 1.1

    def px_on(sym, d):
        if sym not in px:
            return None
        series, ccy = px[sym]
        for i in range(0, 12):
            k = (date.fromisoformat(d) - timedelta(days=i)).isoformat()
            if k in series:
                return series[k]
        return None

    qty = {s: 0.0 for s in syms}
    last_price = {}
    # caja: se parte de la actual y se revierte hacia atrás; se calcula forward desde 0
    # flujo neto diario
    flujos = {}
    for a in acts:
        d = a["date"][:10]
        f = 0.0
        amt = a.get("amount") or 0.0
        fee = a.get("fee") or 0.0
        if (a.get("currency") or "EUR") != "EUR":
            _fx = fx_on(d)
            amt = amt / _fx
            fee = fee / _fx
        t = a["type"]
        if t in CASH_IN:
            f += amt - (fee if t == "DIVIDEND" else 0)
        elif t in CASH_OUT:
            f -= amt + (fee if t in ("FEE", "TAX") else 0)
        elif t == "BUY":
            f -= amt + fee
        elif t == "SELL":
            f += amt - fee
        # TRANSFER_IN/OUT se mueven entre cuentas propias: sin efecto en la caja total
        flujos[d] = flujos.get(d, 0.0) + f

    # caja inicial = actual - suma de todos los flujos
    total_flujos = sum(flujos.values())
    cash = cash_now - total_flujos

    days = []
    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(hoy)
    cur = d0
    while cur <= d1:
        days.append(cur.isoformat())
        cur += timedelta(days=1)

    by_day = {}
    for a in acts:
        by_day.setdefault(a["date"][:10], []).append(a)

    # anclaje: la caja reconstruida no cuadra al céntimo con la real (divisas y ajustes
    # manuales); se reparte la diferencia como offset constante para que el último punto
    # coincida con el patrimonio real de hoy.
    offset = cash_now - (cash + sum(flujos.values()))
    cash += offset

    serie, cash_hist = [], {}
    for d in days:
        for a in by_day.get(d, []):
            t, s = a["type"], a.get("symbol")
            q = a.get("qty") or 0.0
            if s and t in ("BUY", "TRANSFER_IN"):
                qty[s] = qty.get(s, 0.0) + q
            elif s and t in ("SELL", "TRANSFER_OUT"):
                qty[s] = qty.get(s, 0.0) - q
            if s and a.get("unitPrice"):
                last_price[s] = a["unitPrice"]
        cash += flujos.get(d, 0.0)
        cash_hist[d] = cash
        fx = fx_on(d)
        inv = 0.0
        for s, q in qty.items():
            if abs(q) < 1e-9:
                continue
            if s in PRECIO_FIJO:
                inv += q * PRECIO_FIJO[s][1]
                continue
            if s in FORZAR_LEDGER:
                inv += q * (last_price.get(s) or 0.0)
                continue
            p = px_on(s, d)
            if p is None:
                p = last_price.get(s) or 0.0
                ccy = "USD"
            else:
                ccy = px[s][1]
            if ccy == "GBp":
                p = p / 100
            if ccy != "EUR":
                p = p / fx
            inv += q * p
        serie.append({"d": d, "v": round(inv + cash, 2), "inv": round(inv, 2), "cash": round(cash, 2)})

    # --- TWR del patrimonio total (neutraliza flujos externos) ---
    ext = {}
    for a in acts:
        if a["type"] in ("DEPOSIT", "WITHDRAWAL"):
            amt = a.get("amount") or 0.0
            if (a.get("currency") or "EUR") != "EUR":
                amt = amt / fx_on(a["date"][:10])
            ext[a["date"][:10]] = ext.get(a["date"][:10], 0.0) + (amt if a["type"] == "DEPOSIT" else -amt)

    # aportado acumulado (depósitos menos retiradas) para la línea de referencia
    acc = 0.0
    for p in serie:
        acc += ext.get(p["d"], 0.0)
        p["ap"] = round(acc, 2)

    twr, prev = 100.0, None
    for p in serie:
        f = ext.get(p["d"], 0.0)
        if prev and prev > 0:
            r = (p["v"] - f) / prev - 1
            r = max(min(r, 1.0), -0.95)
            twr *= (1 + r)
        p["twr"] = round(twr, 2)
        prev = p["v"]

    # --- comparativa: las mismas aportaciones metidas en el índice el día que entraron ---
    bench = {}
    for k, tick in BENCH.items():
        bser, _ = yh_series(tick)
        if not bser:
            continue
        vb, prev_i = 0.0, None
        for p in serie:
            d = p["d"]
            idx = None
            for j in range(0, 12):
                kk = (date.fromisoformat(d) - timedelta(days=j)).isoformat()
                if kk in bser:
                    idx = bser[kk]
                    break
            r = (idx / prev_i - 1) if (idx and prev_i and prev_i > 0) else 0.0
            vb = vb * (1 + r) + ext.get(d, 0.0)
            vb = max(vb, 0.0)
            p["b_" + k] = round(vb, 2)
            if idx:
                prev_i = idx
        bench[k] = tick

    out = {"ts": int(time.time()), "start": start, "points": serie,
           "bench": bench, "cash_now": round(cash_now, 2), "missing": missing}
    with open(os.path.join(DATA, "series.json"), "w") as f:
        json.dump(out, f)
    u = serie[-1]
    print("puntos", len(serie), "inicio", start)
    print("final v", u["v"], "twr", u["twr"], {k: u.get("b_" + k) for k in bench})
    print("sin precio histórico:", missing)


if __name__ == "__main__":
    main()
