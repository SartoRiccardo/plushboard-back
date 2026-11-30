"""Double-entry finance: accounts (conti), movements (dare/avere legs),
USD/EUR with FX. Stripe/PayPal are TBA — a future daemon will auto-log
external charges with source='stripe'|'paypal' and dedupe on external_id;
manual rows here stay untouched."""
from datetime import datetime
import json

import httpx
from fastapi import HTTPException

from . import engine

CURRENCIES = ("USD", "EUR")


def usd_rate(c, date: str) -> float:
    """USD→EUR for `date`: fx_rates cache first, else frankfurter.dev (free
    ECB feed, no key; weekends/holidays return the previous business day's
    rate — accepted, but stored under the requested date)."""
    row = c.execute("SELECT rate FROM fx_rates WHERE date=?", (date,)).fetchone()
    if row:
        return row["rate"]
    try:
        r = httpx.get(f"https://api.frankfurter.dev/v1/{date}",
                      params={"base": "USD", "symbols": "EUR"}, timeout=15)
        r.raise_for_status()
        rate = float(r.json()["rates"]["EUR"])
    except Exception as e:
        raise RuntimeError("FX rate unavailable — set a manual rate or retry") from e
    c.execute("INSERT INTO fx_rates(date, rate, fetched_at) VALUES(?,?,?)",
              (date, rate, engine.now_iso()))
    return rate


def _account_exists(c, aid: int) -> bool:
    return bool(c.execute("SELECT 1 FROM accounts WHERE id=?", (aid,)).fetchone())


def create_movement(c, date: str, description: str, currency: str, legs: list[dict],
                    source: str = "manual", external_id: str | None = None,
                    rate: float | None = None) -> dict:
    """Insert one movement header + its legs. `legs` = [{account_id, dare,
    avere}]; every violation is a 400. `rate` is the native→EUR rate when
    currency=USD (the caller resolves it: manual_rate or usd_rate); EUR legs
    convert 1:1. Each leg's eur_amount = (dare or avere) * rate."""
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    if currency not in CURRENCIES:
        raise HTTPException(400, f"currency must be one of {list(CURRENCIES)}")
    if currency == "USD" and not (rate and rate > 0):
        raise HTTPException(400, "rate must be > 0 for USD")
    if len(legs) < 2:
        raise HTTPException(400, "a movement needs at least 2 legs")
    rows, dare_sum, avere_sum = [], 0.0, 0.0
    for leg in legs:
        dare, avere, aid = leg.get("dare") or 0, leg.get("avere") or 0, leg.get("account_id")
        if dare < 0 or avere < 0:
            raise HTTPException(400, "dare/avere must be >= 0")
        if dare == 0 and avere == 0:
            raise HTTPException(400, "each leg needs a non-zero dare or avere")
        if not _account_exists(c, aid):
            raise HTTPException(400, f"account {aid} does not exist")
        native = dare or avere
        eur = round(native * rate, 2) if rate else native
        rows.append((aid, dare, avere, eur))
        dare_sum, avere_sum = dare_sum + dare, avere_sum + avere
    if abs(dare_sum - avere_sum) > 0.01:
        raise HTTPException(400, f"unbalanced movement: dare {dare_sum} != avere {avere_sum}")
    cur = c.execute(
        "INSERT INTO movements(date, description, currency, rate, source,"
        " external_id, created_at) VALUES(?,?,?,?,?,?,?)",
        (date, description, currency, rate, source, external_id, engine.now_iso()),
    )
    mid = cur.lastrowid
    c.executemany(
        "INSERT INTO movement_legs(movement_id, account_id, dare, avere, eur_amount)"
        " VALUES(?,?,?,?,?)",
        [(mid, *r) for r in rows],
    )
    return {"ok": True, "id": mid, "rate": rate,
            "eur_amount": sum(r[3] for r in rows)}


def create_multi_movement(c, date: str, description: str,
                          legs: list[dict], source: str = "manual",
                          external_id: str | None = None) -> dict:
    """Mixed-currency movement. Each leg: {account_id, side, amount,
    currency, eur_amount?}. Without eur_amount, dare and avere must balance
    PER CURRENCY; with explicit eur_amounts (provider-truth conversions,
    e.g. Stripe settling USD→EUR), the balance check runs on the EUR sums
    instead. EUR legs convert 1:1, USD legs at the day's fx rate."""
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    if len(legs) < 2:
        raise HTTPException(400, "a movement needs at least 2 legs")
    sums: dict[str, dict[str, float]] = {}
    eur_sums = {"dare": 0.0, "avere": 0.0}
    explicit_eur = False
    normalized = []
    rate = usd_rate(c, date) if any(
        leg["currency"] == "USD" for leg in legs) else None
    for leg in legs:
        if leg["side"] not in ("dare", "avere"):
            raise HTTPException(400, "side must be dare or avere")
        if leg["currency"] not in CURRENCIES:
            raise HTTPException(400, f"currency must be one of {list(CURRENCIES)}")
        if not leg["amount"] > 0:
            raise HTTPException(400, "amount must be > 0")
        if not _account_exists(c, leg["account_id"]):
            raise HTTPException(400, f"account {leg['account_id']} does not exist")
        if leg.get("eur_amount") is not None:
            explicit_eur = True
        else:
            leg = {**leg, "eur_amount": round(leg["amount"] * rate, 2)
                   if rate and leg["currency"] == "USD" else leg["amount"]}
        normalized.append(leg)
        sums.setdefault(leg["currency"], {"dare": 0.0, "avere": 0.0})
        sums[leg["currency"]][leg["side"]] += leg["amount"]
        eur_sums[leg["side"]] += leg["eur_amount"]
    if explicit_eur:
        if abs(eur_sums["dare"] - eur_sums["avere"]) > 0.01:
            raise HTTPException(400, f"unbalanced EUR: dare {eur_sums['dare']:.2f}"
                                     f" != avere {eur_sums['avere']:.2f}")
    else:
        for cur, s in sums.items():
            if abs(s["dare"] - s["avere"]) > 0.01:
                raise HTTPException(400, f"unbalanced {cur}: dare {s['dare']}"
                                         f" != avere {s['avere']}")
    # header rate: EUR per USD, from USD legs only (EUR legs would inflate
    # it). USD dare when present (all-USD macro / PayPal movements), else the
    # USD avere (mixed Stripe sales: dare side is EUR).
    usd_dare = [l for l in normalized
                if l["currency"] == "USD" and l["side"] == "dare"]
    usd_avere = [l for l in normalized
                 if l["currency"] == "USD" and l["side"] == "avere"]
    if usd_dare:
        rate_hdr = round(sum(l["eur_amount"] for l in usd_dare)
                         / sum(l["amount"] for l in usd_dare), 6)
    elif usd_avere:
        rate_hdr = round(sum(l["eur_amount"] for l in usd_avere)
                         / sum(l["amount"] for l in usd_avere), 6)
    else:
        rate_hdr = None
    cur = c.execute(
        "INSERT INTO movements(date, description, currency, rate, source,"
        " external_id, created_at) VALUES(?,?,?,?,?,?,?)",
        (date, description, legs[0]["currency"], rate_hdr,
         source, external_id, engine.now_iso()),
    )
    c.executemany(
        "INSERT INTO movement_legs(movement_id, account_id, dare, avere, eur_amount)"
        " VALUES(?,?,?,?,?)",
        [(cur.lastrowid, leg["account_id"],
          leg["amount"] if leg["side"] == "dare" else 0,
          leg["amount"] if leg["side"] == "avere" else 0,
          leg["eur_amount"]) for leg in normalized],
    )
    return {"ok": True, "id": cur.lastrowid}


def balances_over_time(c) -> dict:
    """Cumulative EUR balance per account at each movement date (same sign
    rule as account_balances), as Recharts-ready rows: {"date", "b<id>"}.
    Accounts with no legs yet are omitted from rows but listed in accounts."""
    accounts = c.execute(
        "SELECT id, name, dare_increases FROM accounts ORDER BY id").fetchall()
    sign = {a["id"]: 1 if a["dare_increases"] else -1 for a in accounts}
    bal = {a["id"]: 0.0 for a in accounts}
    legs = c.execute(
        "SELECT m.date, l.account_id, l.dare, l.eur_amount"
        " FROM movements m JOIN movement_legs l ON l.movement_id=m.id"
        " ORDER BY m.date, m.id, l.id").fetchall()
    points: list[dict] = []
    i = 0
    while i < len(legs):
        date = legs[i]["date"]
        while i < len(legs) and legs[i]["date"] == date:
            aid = legs[i]["account_id"]
            side = 1 if legs[i]["dare"] > 0 else -1
            bal[aid] += sign[aid] * side * legs[i]["eur_amount"]
            i += 1
        points.append({"date": date,
                       **{f"b{aid}": round(v, 2) for aid, v in bal.items()}})
    return {"accounts": [dict(a) for a in accounts], "points": points}


def account_balances(c) -> list[dict]:
    """Per account, EUR-equivalent sums over its legs; balance sign follows
    dare_increases. Ordered by category sort_order then in-category position."""
    rows = c.execute(
        "SELECT a.id, a.name, a.description, a.dare_increases, a.category_id,"
        " a.sort_order,"
        " COALESCE(cc.sort_order, 999999) AS category_order,"
        " COALESCE(SUM(CASE WHEN l.dare>0 THEN l.eur_amount END),0) AS dare_sum,"
        " COALESCE(SUM(CASE WHEN l.avere>0 THEN l.eur_amount END),0) AS avere_sum"
        " FROM accounts a LEFT JOIN movement_legs l ON l.account_id=a.id"
        " LEFT JOIN account_categories cc ON cc.id=a.category_id"
        " GROUP BY a.id ORDER BY category_order, a.sort_order, a.id"
    ).fetchall()
    return [
        {**dict(r),
         "balance": (r["dare_sum"] - r["avere_sum"]) if r["dare_increases"]
                    else (r["avere_sum"] - r["dare_sum"])}
        for r in rows
    ]


def movements_page(c, page: int, per_page: int, q: str | None = None) -> dict:
    where, params = "", []
    if q:
        where, params = "WHERE description LIKE ?", [f"%{q}%"]
    total = c.execute(
        f"SELECT COUNT(*) AS n FROM movements {where}", params).fetchone()["n"]
    heads = c.execute(
        "SELECT id, date, description, currency, source FROM movements"
        f" {where} ORDER BY date DESC, id DESC LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    legs: dict[int, list] = {}
    if heads:
        q = ",".join("?" * len(heads))
        for r in c.execute(
            f"SELECT l.movement_id, a.name, a.dare_increases, l.dare, l.avere,"
            f" l.eur_amount FROM movement_legs l JOIN accounts a ON a.id=l.account_id"
            f" WHERE l.movement_id IN ({q})", [h["id"] for h in heads],
        ):
            legs.setdefault(r["movement_id"], []).append(r)
    items = [
        {**dict(h),
         "legs": [{"account": r["name"], "side": "dare" if r["dare"] > 0 else "avere",
                   "dare_increases": bool(r["dare_increases"]),
                   "eur_amount": r["eur_amount"]} for r in legs.get(h["id"], [])],
         # a balanced movement has dare_sum == avere_sum == its size; summing
         # every leg would report twice the size
         "eur_amount": sum(r["eur_amount"] for r in legs.get(h["id"], [])
                           if r["dare"] > 0)}
        for h in heads
    ]
    return {"items": items, "total": total, "page": page,
            "pages": max(1, -(-total // per_page))}


def totals(c) -> dict:
    dare = c.execute(
        "SELECT COALESCE(SUM(eur_amount),0) AS s FROM movement_legs WHERE dare>0"
    ).fetchone()["s"]
    avere = c.execute(
        "SELECT COALESCE(SUM(eur_amount),0) AS s FROM movement_legs WHERE avere>0"
    ).fetchone()["s"]
    n = c.execute("SELECT COUNT(*) AS n FROM movements").fetchone()["n"]
    return {"dare_eur": dare, "avere_eur": avere, "movements": n}


# --- account categories ---

def categories_list(c) -> list[dict]:
    return [dict(r) for r in c.execute(
        "SELECT * FROM account_categories ORDER BY sort_order, id")]


def category_create(c, name: str, icon: str, sort_order: int | None = None) -> int:
    if not name.strip():
        raise HTTPException(400, "name required")
    if sort_order is None:
        row = c.execute(
            "SELECT COALESCE(MAX(sort_order),-1)+1 AS n FROM account_categories"
        ).fetchone()
        sort_order = row["n"]
    cur = c.execute(
        "INSERT INTO account_categories(name, icon, sort_order, created_at)"
        " VALUES(?,?,?,?)",
        (name.strip(), icon, sort_order, engine.now_iso()),
    )
    return cur.lastrowid


def category_update(c, cid: int, fields: dict) -> None:
    if not c.execute("SELECT 1 FROM account_categories WHERE id=?", (cid,)).fetchone():
        raise HTTPException(404, f"category {cid} does not exist")
    sets = ", ".join(f"{k}=?" for k in fields)  # keys from a fixed pydantic model
    c.execute(f"UPDATE account_categories SET {sets} WHERE id=?",
              (*fields.values(), cid))


def category_delete(c, cid: int) -> None:
    if not c.execute("SELECT 1 FROM account_categories WHERE id=?", (cid,)).fetchone():
        raise HTTPException(404, f"category {cid} does not exist")
    c.execute("UPDATE accounts SET category_id=NULL WHERE category_id=?", (cid,))
    c.execute("DELETE FROM account_categories WHERE id=?", (cid,))


def reorder_accounts(c, items: list[dict]) -> None:
    """Persist a drag-and-drop result: per account, its category and
    position within that category. Unknown accounts are skipped."""
    for it in items:
        aid, cid, order = it["id"], it.get("category_id"), it.get("sort_order", 0)
        if cid is not None and not c.execute(
            "SELECT 1 FROM account_categories WHERE id=?", (cid,)
        ).fetchone():
            raise HTTPException(400, f"category {cid} does not exist")
        c.execute("UPDATE accounts SET category_id=?, sort_order=? WHERE id=?",
                  (cid, order, aid))


# --- movement macros (quick-insert templates) ---

def macros_list(c) -> list[dict]:
    return [dict(r) for r in c.execute(
        "SELECT * FROM movement_macros ORDER BY id")]


def macro_get(c, mid: int) -> dict | None:
    row = c.execute("SELECT * FROM movement_macros WHERE id=?", (mid,)).fetchone()
    return dict(row) if row else None


def _macro_check(c, description_template: str, inputs: list, legs: list) -> None:
    if not isinstance(inputs, list) or not isinstance(legs, list) or not legs:
        raise HTTPException(400, "inputs and legs must be lists, legs non-empty")
    names = [i.get("name") for i in inputs]
    if len(names) != len(inputs) or any(not n for n in names):
        raise HTTPException(400, "every input needs a name")
    accs = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM accounts")}
    for leg in legs:
        if leg.get("account") not in accs:
            raise HTTPException(400, f"unknown account '{leg.get('account')}'")
        if leg.get("side") not in ("dare", "avere"):
            raise HTTPException(400, "side must be dare or avere")
        if leg.get("currency") not in CURRENCIES:
            raise HTTPException(400, "currency must be EUR or USD")
        if not isinstance(leg.get("amount_expr"), str) or not leg["amount_expr"].strip():
            raise HTTPException(400, "amount_expr required")
    # the expressions must compile before we ever run them
    for leg in legs:
        try:
            compile(leg["amount_expr"], "<amount_expr>", "eval")
        except SyntaxError as e:
            raise HTTPException(400, f"bad amount_expr '{leg['amount_expr']}': {e}")
    # {eur} needs at least one money input to exist
    if "{eur}" in description_template and not any(
            i["kind"].startswith("money") for i in inputs):
        raise HTTPException(400, "{eur} in description needs a money input")


def macro_create(c, name: str, description_template: str,
                 inputs: list, legs: list) -> int:
    if not name.strip():
        raise HTTPException(400, "name required")
    _macro_check(c, description_template, inputs, legs)
    accs = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM accounts")}
    resolved = [{**leg, "account_id": accs[leg.pop("account")]} for leg in legs]
    cur = c.execute(
        "INSERT INTO movement_macros(name, description_template, inputs, legs,"
        " created_at) VALUES(?,?,?,?,?)",
        (name.strip(), description_template, json.dumps(inputs),
         json.dumps(resolved), engine.now_iso()))
    return cur.lastrowid


def macro_update(c, mid: int, fields: dict) -> None:
    row = macro_get(c, mid)
    if not row:
        raise HTTPException(404, f"macro {mid} does not exist")
    merged = {
        "description_template": fields.get(
            "description_template", row["description_template"]),
        "inputs": fields.get("inputs", json.loads(row["inputs"])),
        "legs": fields.get("legs", json.loads(row["legs"])),
    }
    _macro_check(c, merged["description_template"], merged["inputs"], merged["legs"])
    accs = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM accounts")}
    resolved = [{**leg, "account_id": accs[leg.pop("account")]} for leg in merged["legs"]]
    c.execute(
        "UPDATE movement_macros SET description_template=?, inputs=?, legs=? WHERE id=?",
        (merged["description_template"], json.dumps(merged["inputs"]),
         json.dumps(resolved), mid))


def macro_delete(c, mid: int) -> None:
    if not macro_get(c, mid):
        raise HTTPException(404, f"macro {mid} does not exist")
    c.execute("DELETE FROM movement_macros WHERE id=?", (mid,))


def macro_run(c, mid: int, values: dict, date: str) -> dict:
    """Instantiate a macro: evaluate leg expressions over the inputs, convert
    money_usd legs to the day's EUR for {eur}, book via create_multi_movement."""
    row = macro_get(c, mid)
    if not row:
        raise HTTPException(404, f"macro {mid} does not exist")
    inputs_spec = json.loads(row["inputs"])
    legs_spec = json.loads(row["legs"])
    # only declared inputs pass through; text stays str, money coerces float
    scope = {}
    for spec in inputs_spec:
        n, kind = spec["name"], spec["kind"]
        v = values.get(n)
        if kind.startswith("money"):
            if v in (None, ""):
                raise HTTPException(400, f"missing input '{n}'")
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"input '{n}' must be a number")
            if not v > 0:
                raise HTTPException(400, f"input '{n}' must be > 0")
        else:
            v = "" if v is None else str(v)  # text inputs are optional
        scope[n] = v
    # ponytail: restricted eval over the owner's own expressions — swap for a
    # tiny expression parser if macros ever become user-facing
    env = {"__builtins__": {}, "abs": abs, "round": round, "min": min, "max": max}
    rate = usd_rate(c, date) if any(
        leg["currency"] == "USD" for leg in legs_spec) else None
    legs = []
    eur_total = 0.0
    for leg in legs_spec:
        try:
            amount = round(eval(leg["amount_expr"], dict(env), dict(scope)), 2)
        except Exception as e:
            raise HTTPException(400, f"amount_expr '{leg['amount_expr']}' failed: {e}")
        if not amount > 0:
            raise HTTPException(400, f"amount_expr '{leg['amount_expr']}' must be > 0")
        eur = round(amount * rate, 2) if leg["currency"] == "USD" else amount
        if leg["side"] == "dare":  # balanced movement: dare side = its size
            eur_total += eur
        legs.append({"account_id": leg["account_id"], "side": leg["side"],
                     "amount": amount, "currency": leg["currency"]})
    description = row["description_template"].format(
        **scope, eur=f"{eur_total:.2f}").strip()
    if not description:
        description = row["name"]  # e.g. Shipping invoice run without a name
    return create_multi_movement(c, date, description, legs)


# --- products ---

def products_list(c) -> list[dict]:
    return [dict(r) for r in c.execute("SELECT * FROM products ORDER BY id")]


def product_create(c, name: str, unit_price: float, currency: str = "EUR") -> int:
    if currency not in CURRENCIES:
        raise HTTPException(400, f"currency must be one of {list(CURRENCIES)}")
    if not unit_price > 0:
        raise HTTPException(400, "unit_price must be > 0")
    cur = c.execute(
        "INSERT INTO products(name, unit_price, currency, created_at) VALUES(?,?,?,?)",
        (name, unit_price, currency, engine.now_iso()),
    )
    return cur.lastrowid


def product_update(c, pid: int, fields: dict) -> None:
    if "currency" in fields and fields["currency"] not in CURRENCIES:
        raise HTTPException(400, f"currency must be one of {list(CURRENCIES)}")
    if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, f"product {pid} does not exist")
    sets = ", ".join(f"{k}=?" for k in fields)  # keys from a fixed pydantic model
    c.execute(f"UPDATE products SET {sets} WHERE id=?", (*fields.values(), pid))


def product_delete(c, pid: int) -> None:
    if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, f"product {pid} does not exist")
    c.execute("DELETE FROM products WHERE id=?", (pid,))
