#!/usr/bin/env python3
"""Motor de la cartera: FIFO con FX histórico sobre el ledger de operaciones."""
import bisect
import collections
import json
import os
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
FX_FILE = os.path.join(DATA, "fx_eurusd.json")

# Ajustes locales (no se publican): data/config.json
# {"coste_entrada": {"SIMBOLO|YYYY-MM-DD": importe_eur}, "alias_cuenta": {"NombreWF": "NombreVisible"}}
def _config():
    try:
        with open(os.path.join(DATA, "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_CFG = _config()
COSTE_ENTRADA = {tuple(k.split("|")): v for k, v in (_CFG.get("coste_entrada") or {}).items()}
ALIAS_CUENTA = _CFG.get("alias_cuenta") or {}
# cuentas que se consideran futuros/derivados (configurable en data/config.json)
FUTUROS = set(_CFG.get("cuentas_futuros") or [])


def futuros_cuentas():
    """Se relee del config en cada uso: se puede cambiar desde la app sin reiniciar."""
    return set(_config().get("cuentas_futuros") or [])


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 cartera/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fx_map(target_days=2000):
    """EUR/USD diario. Yahoo da USD por 1 EUR."""
    try:
        if os.path.exists(FX_FILE):
            d = json.load(open(FX_FILE))
            if time.time() - d.get("_ts", 0) < 86400 and len(d.get("rates", {})) > 100:
                return d["rates"]
    except Exception:
        pass
    rates = {}
    try:
        raw = _get("https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X?range=5y&interval=1d")
        res = raw["chart"]["result"][0]
        for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
            if c:
                rates[time.strftime("%Y-%m-%d", time.gmtime(t))] = c
        json.dump({"_ts": time.time(), "rates": rates}, open(FX_FILE, "w"))
    except Exception:
        if os.path.exists(FX_FILE):
            return json.load(open(FX_FILE)).get("rates", {})
    return rates


def load_ledger():
    L = json.load(open(os.path.join(DATA, "ledger.json"), encoding="utf-8"))
    # apuntes metidos a mano: viven aparte para que reimportar no los borre
    p = os.path.join(DATA, "manual.json")
    if os.path.exists(p):
        try:
            extra = json.load(open(p, encoding="utf-8")).get("activities", [])
            L = {**L, "activities": list(L.get("activities", [])) + extra}
        except Exception:
            pass
    return L


def add_manual(act):
    """Añade (o sustituye por id) un apunte manual y devuelve la lista."""
    import uuid
    p = os.path.join(DATA, "manual.json")
    data = {"activities": []}
    if os.path.exists(p):
        try:
            data = json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    acts = [a for a in data.get("activities", []) if a.get("id") != act.get("id")]
    act = {**act, "id": act.get("id") or "m-" + uuid.uuid4().hex[:12], "manual": True}
    acts.append(act)
    acts.sort(key=lambda x: x.get("date") or "")
    json.dump({"activities": acts}, open(p, "w"), ensure_ascii=False, indent=1)
    return act


def del_manual(act_id):
    p = os.path.join(DATA, "manual.json")
    if not os.path.exists(p):
        return False
    data = json.load(open(p, encoding="utf-8"))
    antes = len(data.get("activities", []))
    data["activities"] = [a for a in data["activities"] if a.get("id") != act_id]
    json.dump(data, open(p, "w"), ensure_ascii=False, indent=1)
    return len(data["activities"]) < antes


def load_json(name, default=None):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    return json.load(open(p, encoding="utf-8"))


def build(fx_now=None):
    """Devuelve posiciones, realizado y movimientos calculados desde el ledger."""
    L = load_ledger()
    acts = sorted(L["activities"], key=lambda x: (x["date"] or "", x["type"] or ""))
    rates = fx_map()
    days = sorted(rates)

    def rate_on(date):
        d = (date or "")[:10]
        i = bisect.bisect_right(days, d) - 1
        return rates[days[max(i, 0)]] if days else 1.08

    def to_eur(amount, ccy, date):
        if amount is None:
            return None
        amount = float(amount)
        if (ccy or "EUR").upper() == "EUR":
            return amount
        return amount / rate_on(date)

    # transferencias internas: OUT e IN del mismo símbolo, cantidad y fecha (±1 día)
    outs = [a for a in acts if a["type"] == "TRANSFER_OUT" and a["qty"]]
    ins = [a for a in acts if a["type"] == "TRANSFER_IN" and a["qty"]]
    internos = set()
    for o in outs:
        for i in ins:
            if (o["symbol"] == i["symbol"] and o["id"] != i["id"]
                    and abs(float(o["qty"]) - float(i["qty"])) / float(o["qty"]) < 0.005
                    and (o["date"] or "")[:10] == (i["date"] or "")[:10]):
                internos.add(o["id"]); internos.add(i["id"])
                break

    lotes = collections.defaultdict(list)   # sym -> [[qty, coste_eur], ...]
    cuentas = collections.defaultdict(lambda: collections.defaultdict(float))  # sym -> {cuenta: qty}
    realizado = collections.defaultdict(float)
    realizado_year = collections.defaultdict(float)
    ganado_year = collections.defaultdict(float)   # solo ventas en positivo
    perdido_year = collections.defaultdict(float)  # solo ventas en negativo
    # desglose por producto: futuros (cuentas de config.json) vs spot
    FUTUROS = futuros_cuentas()
    fut_ganado = collections.defaultdict(float)
    fut_perdido = collections.defaultdict(float)
    spot_ganado = collections.defaultdict(float)
    spot_perdido = collections.defaultdict(float)
    sin_coste = []
    rentas_year = collections.defaultdict(float)
    cash_acc = collections.defaultdict(float)
    SIGNO = {"BUY": -1, "SELL": 1, "DEPOSIT": 1, "WITHDRAWAL": -1, "FEE": -1,
             "DIVIDEND": 1, "INTEREST": 1, "CREDIT": 1, "TAX": -1,
             "TRANSFER_IN": 1, "TRANSFER_OUT": -1}
    movs = []
    ventas = []   # detalle de cada venta: de aqui salen las ganancias y perdidas

    for a in acts:
        t, sym = a["type"], a["symbol"]
        q = abs(float(a["qty"])) if a["qty"] else None
        amt_eur = to_eur(a["amount"], a["currency"], a["date"])
        fee_eur = to_eur(a["fee"], a["currency"], a["date"]) or 0.0
        acc = ALIAS_CUENTA.get(a["account"], a["account"])
        year = (a["date"] or "")[:4]

        if sym and q:
            if t == "BUY":
                coste = (amt_eur or 0.0) + fee_eur
                lotes[sym].append([q, coste])
                cuentas[sym][acc] += q
            elif t == "SELL":
                neto = (amt_eur or 0.0) - fee_eur
                resta, coste_vendido = q, 0.0
                while resta > 1e-12 and lotes[sym]:
                    lote = lotes[sym][0]
                    take = min(resta, lote[0])
                    parte = lote[1] * (take / lote[0])
                    coste_vendido += parte
                    lote[0] -= take
                    lote[1] -= parte
                    resta -= take
                    if lote[0] <= 1e-12:
                        lotes[sym].pop(0)
                if resta > 1e-6:
                    # venta sin lotes suficientes: no hay coste fiable, no se inventa
                    sin_coste.append({"date": a["date"], "symbol": sym, "qty": q,
                                      "neto_eur": round(neto, 2), "faltan": round(resta, 8),
                                      "account": acc})
                else:
                    g = neto - coste_vendido
                    ventas.append({"date": (a["date"] or "")[:10], "symbol": sym, "account": acc,
                                   "qty": round(q, 6), "neto": round(neto, 2),
                                   "coste": round(coste_vendido, 2), "resultado": round(g, 2),
                                   "producto": "futuros" if acc in FUTUROS else "spot"})
                    realizado[sym] += g
                    realizado_year[year] += g
                    if g >= 0:
                        ganado_year[year] += g
                        (fut_ganado if acc in FUTUROS else spot_ganado)[year] += g
                    else:
                        perdido_year[year] += g
                        (fut_perdido if acc in FUTUROS else spot_perdido)[year] += g
                cuentas[sym][acc] -= q
            elif t == "TRANSFER_IN":
                if a["id"] not in internos:
                    coste = COSTE_ENTRADA.get((sym, (a["date"] or "")[:10]))
                    lotes[sym].append([q, coste or 0.0])
                cuentas[sym][acc] += q
            elif t == "TRANSFER_OUT":
                resta = 0 if a["id"] in internos else q
                while resta > 1e-12 and lotes[sym]:
                    lote = lotes[sym][0]
                    take = min(resta, lote[0])
                    parte = lote[1] * (take / lote[0])
                    lote[0] -= take
                    lote[1] -= parte
                    resta -= take
                    if lote[0] <= 1e-12:
                        lotes[sym].pop(0)
                cuentas[sym][acc] -= q

        if amt_eur is not None and t in SIGNO:
            cash_acc[acc] += SIGNO[t] * amt_eur

        if t == "DIVIDEND":
            # rentas: van aparte del resultado de ventas, no se mezclan
            rentas_year[year] += amt_eur or 0.0

        # resultado de futuros: en esas cuentas los apuntes son ajustes (INTEREST/CREDIT = ganado,
        # FEE/TAX = perdido); no hay compras/ventas con lotes
        if acc in FUTUROS:
            if t in ("INTEREST", "CREDIT") and amt_eur:
                fut_ganado[year] += amt_eur
            elif t in ("FEE", "TAX") and amt_eur:
                fut_perdido[year] -= amt_eur

        movs.append({
            "date": a["date"], "type": t, "symbol": sym, "account": acc,
            "qty": q, "price": a["unitPrice"], "amount_eur": round(amt_eur, 2) if amt_eur is not None else None,
            "ccy": a["currency"], "fee_eur": round(fee_eur, 2) if fee_eur else None,
            "notes": a["notes"],
        })

    pos = {}
    for sym, ls in lotes.items():
        qty = sum(l[0] for l in ls)
        if abs(qty) > 1e-6:
            pos[sym] = {"qty": qty, "cost_eur": sum(l[1] for l in ls),
                        "accounts": {k: v for k, v in cuentas[sym].items() if abs(v) > 1e-6}}

    movs.sort(key=lambda m: m["date"] or "", reverse=True)
    return {"positions": pos, "realized": dict(realizado), "realized_year": dict(realizado_year),
            "ganado_year": dict(ganado_year), "perdido_year": dict(perdido_year),
            "fut_ganado": dict(fut_ganado), "fut_perdido": dict(fut_perdido),
            "spot_ganado": dict(spot_ganado), "spot_perdido": dict(spot_perdido),
            "ventas": ventas,
            "movs": movs, "fx_now": fx_now, "accounts": L.get("accounts", {}),
            "sin_coste": sin_coste, "rentas_year": dict(rentas_year),
            "cash_derived": dict(cash_acc)}


if __name__ == "__main__":
    b = build()
    tot = sum(p["cost_eur"] for p in b["positions"].values())
    print(f"posiciones {len(b['positions'])} · coste {tot:,.2f} €")
    for s, p in sorted(b["positions"].items(), key=lambda x: -x[1]["cost_eur"]):
        print(f"  {s:8} {p['qty']:>14.6f}  {p['cost_eur']:>10.2f} €  {p['accounts']}")
    print("\nrealizado por año:", {k: round(v, 2) for k, v in sorted(b["realized_year"].items())})
    print("movimientos:", len(b["movs"]))
    print("rentas por año:", {k: round(v,2) for k,v in sorted(b["rentas_year"].items())})
    print("ventas sin coste:", len(b["sin_coste"]))
    for v in b["sin_coste"][:10]:
        print("   ", v)


# ---------------------------------------------------------------- caja
def refresh_cash(mcp_url, token, dest=None):
    """Actualiza cash.json con los saldos reales del MCP. Devuelve n cuentas."""
    import json as _json
    import urllib.request as _u
    dest = dest or os.path.join(DATA, "cash.json")
    sid = {}

    def post(payload, session=None):
        req = _u.Request(mcp_url, data=_json.dumps(payload).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if session:
            req.add_header("Mcp-Session-Id", session)
        with _u.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            ns = r.headers.get("Mcp-Session-Id")
        obj = None
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if line.startswith("{"):
                try:
                    obj = _json.loads(line)
                except _json.JSONDecodeError:
                    continue
        return obj, ns

    def rpc(method, params, _id=None):
        obj, _ = post({"jsonrpc": "2.0", "id": _id or 2, "method": method, "params": params}, sid.get("id"))
        if obj is None:
            raise RuntimeError("respuesta vacía")
        if "error" in obj:
            raise RuntimeError(str(obj["error"]))
        return obj["result"]

    obj, s0 = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "cartera", "version": "1.0"}}})
    sid["id"] = s0
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid.get("id"))
    res = rpc("tools/call", {"name": "get_cash_balances", "arguments": {}})
    if isinstance(res, dict) and "structuredContent" in res:
        cb = res["structuredContent"]
    else:
        txt = "".join(c.get("text", "") for c in res.get("content", []))
        cb = _json.loads(txt)

    def ccy_real(c):
        saldos = [b for b in c.get("balances", []) if abs(b.get("amount") or 0) > 0.01]
        return saldos[0]["currency"] if saldos else c.get("accountCurrency")

    cash = [{"account": c.get("accountName"), "ccy": ccy_real(c),
             "amount": round(c.get("totalAccountCurrency") or 0, 2),
             "eur": round(c.get("totalBaseCurrency") or 0, 2)}
            for c in cb.get("accounts", []) if abs(c.get("totalBaseCurrency") or 0) > 0.01]
    _json.dump({"accounts": cash}, open(dest, "w"), ensure_ascii=False, indent=1)
    return len(cash)


# ---------------------------------------------------------------- import MCP
def wf_export(mcp_url, token, dest=None):
    """Descarga todas las actividades del MCP de Wealthfolio y escribe ledger.json."""
    import json as _json
    import urllib.request as _u
    dest = dest or os.path.join(DATA, "ledger.json")
    sid = {}

    def post(payload, session=None):
        req = _u.Request(mcp_url, data=_json.dumps(payload).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if session:
            req.add_header("Mcp-Session-Id", session)
        with _u.urlopen(req, timeout=60) as r:
            raw = r.read().decode()
            new_sid = r.headers.get("Mcp-Session-Id")
        obj = None
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if line.startswith("{"):
                try:
                    obj = _json.loads(line)
                except _json.JSONDecodeError:
                    continue
        return obj, new_sid

    def call(tool, args):
        obj, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}, sid.get("id"))
        if obj is None:
            raise RuntimeError("respuesta vacía del MCP")
        if "error" in obj:
            raise RuntimeError(str(obj["error"]))
        res = obj["result"]
        if isinstance(res, dict) and "structuredContent" in res:
            return res["structuredContent"]
        txt = "".join(c.get("text", "") for c in res.get("content", []))
        try:
            return _json.loads(txt)
        except Exception:
            return txt

    def handshake():
        obj, s = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                  "clientInfo": {"name": "cartera", "version": "1.0"}}})
        sid["id"] = s
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid.get("id"))
        return sid.get("id")

    handshake()
    acc = call("get_accounts", {"displayMode": "compact"})
    cuentas = acc.get("accounts", acc if isinstance(acc, list) else [])
    ledger, names = [], {}
    for a in cuentas:
        names[a["id"]] = a.get("name")
        try:
            r = call("search_activities", {"accountId": a["id"], "pageSize": 500})
        except Exception:
            continue
        for x in r.get("activities", []):
            ledger.append({
                "id": x.get("id"), "accountId": a["id"], "account": a.get("name"),
                "date": x.get("date"), "type": x.get("activityType"),
                "symbol": x.get("symbol"), "assetId": x.get("assetId"),
                "qty": x.get("quantity"), "unitPrice": x.get("unitPrice"),
                "amount": x.get("amount"), "fee": x.get("fee"),
                "currency": x.get("currency"), "notes": x.get("notes"),
            })
    if not ledger:
        raise RuntimeError("el MCP no devolvió operaciones")
    ledger.sort(key=lambda x: (x["date"] or "", x["account"]))
    _json.dump({"exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "accounts": names, "activities": ledger},
               open(dest, "w"), ensure_ascii=False, indent=1)
    # liquidez real por cuenta
    try:
        cb = call("get_cash_balances", {})
        def ccy_real(c):
            saldos = [b for b in c.get("balances", []) if abs(b.get("amount") or 0) > 0.01]
            return saldos[0]["currency"] if saldos else c.get("accountCurrency")

        cash = [{"account": c.get("accountName"), "ccy": ccy_real(c),
                 "amount": round(c.get("totalAccountCurrency") or 0, 2),
                 "eur": round(c.get("totalBaseCurrency") or 0, 2)}
                for c in cb.get("accounts", []) if abs(c.get("totalBaseCurrency") or 0) > 0.01]
        _json.dump({"accounts": cash}, open(os.path.join(DATA, "cash.json"), "w"), ensure_ascii=False, indent=1)
    except Exception:
        pass
    _json.dump({"url": mcp_url, "token": token}, open(os.path.join(DATA, "source.json"), "w"))
    return len(ledger)
