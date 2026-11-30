"""Stripe/PayPal → ledger daemon.

Every `intervals.finance_sync` (default 2h) pulls new charges/transactions,
classifies them, and — unless `finance_sync_dry_run` is true or the finance
account mapping is unset — logs movements:

- Stripe charge with Ko-fi metadata → tip (same legs as a sale, fee split)
- Stripe charge without it, succeeded → sale → avere = finance_accounts.stripe_avere
  (product attribution: fetch the public receipt page, match line-item names
   against the Products table — the charge total includes shipping, so amount
   matching is wrong; receipt matching is exact. Verified 2026-10-07:
   $59.97 receipt contains "Mini Nareko × 1 $48.00".)
- PayPal transaction (type T0006 payment, status S) → sale via subject/note
  matching (Transaction Search API; 403s until the app's "Transaction
  Search" feature is enabled).

Dedup: every movement carries source + external_id (provider tx id), so a
charge is never logged twice. Dry-run emits finance_sync_dry alerts with the
charge id instead of writing movements — flip `finance_sync_dry_run` to
false once the proposals look right.
"""
import json
import re
from datetime import datetime, timedelta, timezone

import httpx

from . import config, db, engine, finance

STRIPE_BASE = "https://api.stripe.com/v1"
PAYPAL_BASE = "https://api-m.paypal.com"


def _stripe_get(path: str, **params) -> dict:
    key = config.env("STRIPE_API_KEY")
    if not key:
        raise RuntimeError("STRIPE_API_KEY not set")
    r = httpx.get(f"{STRIPE_BASE}{path}", params=params,
                  headers={"Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def _paypal_token() -> str:
    cid, sec = config.env("PAYPAL_CLIENT_ID"), config.env("PAYPAL_SECRET") or \
        config.env("PAYPAL_CLIENT_SECRET")
    if not (cid and sec):
        raise RuntimeError("PAYPAL_CLIENT_ID / PAYPAL_CLIENT_SECRET not set")
    r = httpx.post(f"{PAYPAL_BASE}/v1/oauth2/token", auth=(cid, sec),
                   data={"grant_type": "client_credentials"}, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def _receipt_products(receipt_url: str, product_names: list[str]) -> list[tuple[str, int]]:
    """Fetch the public receipt page and return matched line items as
    (product, qty) — an order can contain several products (2026-11-29:
    Mini Kaguya ×1 + Mini Nareko ×1 in one order). A FULL product name in
    the receipt text wins over first-token heuristics ("Mini" alone matches
    every 'Mini …' product and misattributed two real sales)."""
    try:
        html = httpx.get(receipt_url, timeout=30).text
    except Exception:
        return []
    text = re.sub(r"<[^>]+>", " ", html)
    found = []
    for name in product_names:  # full name beats any token
        if len(name) < 4 or not re.search(re.escape(name), text, re.I):
            continue
        m = re.search(re.escape(name) + r"\s*×\s*(\d+)", text, re.I)
        found.append((name, int(m.group(1)) if m else 1))
    if found:
        return found
    for name in product_names:
        head = name.split()[0] if name.split() else name  # "Mini Nareko…" → "Mini"
        if len(head) >= 4 and re.search(re.escape(head), text, re.I):
            return [(name, 1)]
    return []


def _account_by_name(c, name: str) -> int | None:
    row = c.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
    return row["id"] if row else None


def propose_payouts(c, since_ts: float) -> list[dict]:
    """Paid Stripe payouts (balance → bank) as ledger transfers:
    dare Banca (net), dare Commissioni (fee), avere Banca (Stripe) (gross).
    The Stripe-balance side is already credited by sale/tip movements, so
    payouts complete the money's path without double-counting income."""
    data = _stripe_get("/payouts", limit=100, status="paid",
                       **{"created[gte]": int(since_ts)})
    bank = _account_by_name(c, "Banca")
    fees = _account_by_name(c, "Commissioni")
    stripe_bal = _account_by_name(c, "Banca (Stripe)")
    out = []
    for p in data.get("data", []):
        amount = p.get("amount", 0) / 100
        if amount <= 0:
            continue
        # the payout's balance transaction carries fee_details: [{amount: ¢}]
        tx = _stripe_get("/balance/history", limit=1,
                         **{"type": "payout", "payout": p.get("id")})
        fee_details = (tx.get("data") or [{}])[0].get("fee_details", [])
        fee = sum(f.get("amount", 0) for f in fee_details) / 100
        net = round(amount - fee, 2)
        created = p.get("arrival_date") or p.get("created") or 0
        date = datetime.fromtimestamp(created, tz=engine.ROME).date().isoformat()
        out.append({
            "source": "stripe_payout",
            "external_id": p.get("id"),
            "date": date,
            "amount": amount,
            "currency": p.get("currency", "eur").upper(),
            "kind": "payout",
            "fee": fee,
            "net": net,
            "bank": bank,
            "fees": fees,
            "stripe_balance": stripe_bal,
        })
    return out


def _stripe_since(c) -> float:
    ts = engine.get_setting(c, "finance_sync_since")
    if ts:
        return datetime.fromisoformat(ts).timestamp() - 3600  # 1h overlap, dedup handles it
    return (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()


# --- classification ---

def propose_stripe(c, since_ts: float) -> list[dict]:
    """New succeeded Stripe charges → proposed ledger entries. Booking is
    anchored on the charge's BALANCE TRANSACTION, not the charge: Ko-fi
    takes an application fee out before the money reaches the balance, so
    amount − Stripe fee ≠ what Banca (Stripe) actually receives. The app
    fee goes to Commissioni like every other Ko-Fi fee in the ledger."""
    data = _stripe_get("/charges", limit=100,
                       **{"created[gte]": int(since_ts),
                          "expand[]": "data.balance_transaction"})
    product_names = [p["name"] for p in finance.products_list(c)]
    out = []
    for ch in data.get("data", []):
        kofi = "Ko-fi" in json.dumps(ch.get("metadata") or {})
        if ch["status"] != "succeeded":
            continue
        date = datetime.fromtimestamp(ch["created"], tz=engine.ROME).date().isoformat()
        gross = ch["amount"] / 100
        bt = ch.get("balance_transaction") or {}
        # bt.net (amount - fee) is the TRUE balance impact — verified against
        # payouts: every Ko-fi batch nets out to exactly 0 after its payout.
        net = bt.get("net", ch["amount"]) / 100
        stripe_fee = round(bt.get("amount", ch["amount"]) / 100 - net, 2)
        app_fee = round(gross - net - stripe_fee, 2)  # Ko-fi's cut
        out.append({
            "source": "stripe",
            "external_id": ch["id"],
            "date": date,
            "amount": gross,
            "net": net,
            "fee": stripe_fee,
            "app_fee": app_fee,
            "currency": ch["currency"].upper(),
            "kind": "kofi" if kofi else "sale",
            "product": None,
        })
        if not kofi:
            entry = out[-1]
            entry["products"] = _receipt_products(ch.get("receipt_url"),
                                                  product_names)
    return out


def _paypal_get(path: str) -> dict:
    r = httpx.get(f"{PAYPAL_BASE}{path}",
                  headers={"Authorization": f"Bearer {_paypal_token()}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def _paypal_products(ref: str, product_names: list[str]) -> list[tuple[str, int]]:
    """Capture → checkout order → line items: the reporting feed has no
    product info (subject/note are NULL on Ko-fi/Bagisto payments), but the
    order's purchase_units carry names + SKUs + quantities. Returns
    [(product, qty)], qty summed per matched product."""
    out: dict[str, int] = {}
    try:
        cap = _paypal_get(f"/v2/payments/captures/{ref}")
        oid = (cap.get("supplementary_data", {}).get("related_ids", {})
               .get("order_id"))
        if not oid:
            return []
        order = _paypal_get(f"/v2/checkout/orders/{oid}")
        for item in order.get("purchase_units", [{}])[0].get("items", []):
            name = item.get("name", "")
            qty = int(item.get("quantity") or 1)
            for p in product_names:  # exact first, then token fallback
                if name.lower() == p.lower():
                    out[p] = out.get(p, 0) + qty
                    break
            else:
                for p in product_names:
                    head = p.split()[0] if p.split() else p
                    if len(head) >= 4 and head.lower() in name.lower():
                        out[p] = out.get(p, 0) + qty
                        break
    except Exception:
        return []
    return list(out.items())


def propose_paypal(c, since_date: str) -> list[dict]:
    # window is clamped to PayPal's hard 31-day reporting limit
    since_date = max(since_date, (datetime.now(timezone.utc)
                                  - timedelta(days=30)).date().isoformat())
    product_names = [p["name"] for p in finance.products_list(c)]
    r = httpx.get(f"{PAYPAL_BASE}/v1/reporting/transactions",
                  params={"start_date": f"{since_date}T00:00:00Z",
                          "end_date": datetime.now(timezone.utc)
                          .strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "fields": "all", "per_page": 100},
                  headers={"Authorization": f"Bearer {_paypal_token()}"}, timeout=30)
    if r.status_code == 403:
        raise RuntimeError("PayPal Transaction Search API not enabled for this app")
    r.raise_for_status()
    out = []
    for tx in r.json().get("transaction_details", []):
        ti = tx.get("transaction_info", {})
        if ti.get("transaction_status") != "S":
            continue
        amt = ti.get("transaction_amount") or {}
        value = float(amt.get("value") or 0)
        # payments received only (T0006): everything else on this account —
        # personal spend, top-ups, Apple/Steam — stays out of the ledger
        if value < 2.0 or ti.get("transaction_event_code") != "T0006":
            continue
        fee = ti.get("fee_amount") or {}
        fee_val = abs(float(fee.get("value") or 0))
        fee_cur = (fee.get("currency_code") or "").upper()
        ref = ti.get("paypal_reference_id")
        out.append({
            "source": "paypal",
            "external_id": ti.get("transaction_id"),
            "date": (ti.get("transaction_initiation_date") or "")[:10],
            "amount": value,
            "currency": amt.get("currency_code") or "USD",
            "kind": "sale",
            # a fee quoted in another currency (converted payout) is unreliable
            # for leg math — drop it and book 2-leg
            "fee": fee_val if fee_cur == (amt.get("currency_code") or "USD") else None,
            "products": _paypal_products(ref, product_names) if ref else [],
            "subject": (ti.get("transaction_subject") or "")[:80],
        })
    return out


# --- sync entry (called by the scheduler) ---

def _already_logged(c, source: str, external_id: str) -> bool:
    return c.execute(
        "SELECT 1 FROM movements WHERE source=? AND external_id=? LIMIT 1",
        (source, external_id),
    ).fetchone() is not None


def _log_proposed(c, p: dict, accounts: dict, dry_run: bool) -> str:
    rate = finance.usd_rate(c, p["date"]) if p["currency"] == "USD" else None
    eur = round(p["amount"] * rate, 2) if rate else p["amount"]
    if p["kind"] == "payout":
        legs = None
        if p.get("bank") and p.get("stripe_balance"):
            legs = [
                {"account_id": p["bank"], "dare": p["net"], "avere": 0},
                {"account_id": p["stripe_balance"], "dare": 0, "avere": p["amount"]},
            ]
            if p.get("fee") and p.get("fees"):
                legs.insert(1, {"account_id": p["fees"], "dare": p["fee"], "avere": 0})
        desc = "Stripe payout to bank"
        if dry_run or legs is None:
            return (f"dry-run: would log payout {p['amount']:.2f} {p['currency']}"
                    f" (€{eur:.2f}) — {desc} [{p['external_id']}]")
        finance.create_movement(
            c, p["date"], desc, p["currency"], legs,
            source="stripe_payout", external_id=p["external_id"],
            rate=rate if p["currency"] == "USD" else None,
        )
        return f"logged payout {p['amount']:.2f} {p['currency']} — {desc}"
    dare = accounts.get("paypal_dare" if p["source"] == "paypal" else "stripe_dare")
    avere = accounts.get("stripe_avere" if p["source"] == "stripe"
                         else "paypal_avere")
    prods = p.get("products") or []
    label = " + ".join(n if q == 1 else f"{n} ×{q}" for n, q in prods)
    desc = ("Ko-fi tip" if p["kind"] == "kofi" else
            ("Stripe sale" if p["source"] == "stripe" else "PayPal payment")) + \
        (f" — {label}" if label else "")
    if p["kind"] != "kofi" and p.get("subject"):
        desc += f" ({p['subject']})"
    # book the sale the way the owner's ledger does: bank gets the net,
    # fees and COGS on the dare side, sales + inventory on the avere side.
    # Fee from the provider; COGS from the product's unit_price (quantity
    # assumed 1). Falls back to fewer legs when fee/product/account is
    # missing.
    gross, net, fees = p["amount"], p.get("net"), round(p.get("fee") or 0, 2)
    fees_acc = _account_by_name(c, "Commissioni")
    cogs_acc = _account_by_name(c, "Costo del venduto")
    inv_acc = _account_by_name(c, "Magazzino")
    products = finance.products_list(c)
    if p["source"] == "stripe":
        # Stripe settles this account in EUR: the balance received is the
        # balance transaction's EUR net, the fees are EUR (incl. the USD→EUR
        # conversion fee). Vendita keeps the native USD at the provider-truth
        # EUR conversion — a mixed movement balancing in EUR, like the
        # importer's Ko-Fi rows. COGS books at the product's EUR price.
        eur_gross = round((net or gross) + fees, 2)
        legs = [
            {"account_id": dare, "side": "dare", "amount": net or gross,
             "currency": "EUR", "eur_amount": net or gross},
            {"account_id": avere, "side": "avere", "amount": gross,
             "currency": "USD", "eur_amount": eur_gross},
        ]
        if fees and fees_acc:
            legs.insert(1, {"account_id": fees_acc, "side": "dare",
                            "amount": fees, "currency": "EUR", "eur_amount": fees})
        # one consolidated COGS pair for the whole order
        cost = 0.0
        for pname, qty in prods:
            prod = next((x for x in products if x["name"] == pname), None)
            if prod and prod["currency"] == "EUR":
                cost += prod["unit_price"] * qty
        cost = round(cost, 2)
        if cost and cogs_acc and inv_acc:
            legs += [
                {"account_id": cogs_acc, "side": "dare", "amount": cost,
                 "currency": "EUR", "eur_amount": cost},
                {"account_id": inv_acc, "side": "avere", "amount": cost,
                 "currency": "EUR", "eur_amount": cost},
            ]
    else:
        # PayPal books in the payment's native currency with EUR legs derived
        # from the fx rate — fee EUR is the residual (gross − net) so the
        # movement balances in EUR to the cent (no independent per-leg rounding).
        native = p["currency"]
        net = round(gross - fees, 2)
        net_eur = round(net * rate, 2) if rate else net
        gross_eur = round(gross * rate, 2) if rate else gross
        legs = [
            {"account_id": dare, "side": "dare", "amount": net,
             "currency": native, "eur_amount": net_eur},
            {"account_id": avere, "side": "avere", "amount": gross,
             "currency": native, "eur_amount": gross_eur},
        ]
        if fees and fees_acc:
            legs.insert(1, {"account_id": fees_acc, "side": "dare",
                            "amount": fees, "currency": native,
                            "eur_amount": gross_eur - net_eur})
        # one consolidated COGS pair for the whole order
        cost = cost_eur = 0.0
        ok = True
        for pname, qty in prods:
            prod = next((x for x in products if x["name"] == pname), None)
            if not prod:
                continue
            price, pcur = prod["unit_price"], prod["currency"]
            unit_eur = price if pcur == "EUR" else \
                (round(price * rate, 2) if rate else None)
            unit_native = price if pcur == native else \
                (round(price / rate, 2) if rate and native == "USD" else None)
            if not (unit_native and unit_eur):
                ok = False  # ponytail: crossed USD product/EUR charge unsupported
                break
            cost += unit_native * qty
            cost_eur += unit_eur * qty
        if ok and cost and cogs_acc and inv_acc:
            legs += [
                {"account_id": cogs_acc, "side": "dare",
                 "amount": round(cost, 2), "currency": native,
                 "eur_amount": round(cost_eur, 2)},
                {"account_id": inv_acc, "side": "avere",
                 "amount": round(cost, 2), "currency": native,
                 "eur_amount": round(cost_eur, 2)},
            ]
    if dry_run or not (dare and avere):
        return (f"dry-run: would log {p['amount']:.2f} {p['currency']} "
                f"(€{eur:.2f}) — {desc} [{p['external_id']}]")
    finance.create_multi_movement(
        c, p["date"], desc, legs,
        source=p["source"], external_id=p["external_id"],
    )
    return f"logged {p['amount']:.2f} {p['currency']} — {desc}"


def run_sync(dry_run: bool | None = None) -> dict:
    """Scheduler entry. Returns a summary; every action also lands in the
    alert feed when dry-run so proposals are reviewable."""
    results: dict = {"actions": [], "errors": [], "dry_run": None}
    with db.db() as c:
        accounts = engine.get_setting(c, "finance_accounts", {}) or {}
        if dry_run is None:
            dry_run = engine.get_setting(c, "finance_sync_dry_run", True)
        configured = all(accounts.get(k)
                         for k in ("stripe_dare", "stripe_avere",
                                   "paypal_dare", "paypal_avere"))
        results["dry_run"] = dry_run or not configured
        since_ts = _stripe_since(c)
        since_date = datetime.fromtimestamp(since_ts, timezone.utc).date().isoformat()
        engine.set_setting(c, "finance_sync_since", engine.now_iso())

        def surface(msg: str) -> None:
            results["actions"].append(msg)
            if results["dry_run"]:
                engine.emit_alert(c, "finance_sync_dry", "info", msg, "/finance", {})

        ignored = set(engine.get_setting(c, "finance_sync_ignored", []) or [])

        def propose_and_log(propose, already, source):
            for p in propose():
                try:
                    if not p.get("external_id") or p["external_id"] in ignored \
                            or already(p["source"], p["external_id"]):
                        continue
                    surface(_log_proposed(c, p, accounts, results["dry_run"]))
                except Exception as e:
                    results["errors"].append(f"{source} {p.get('external_id')}: {e}")

        try:
            propose_and_log(lambda: propose_stripe(c, since_ts),
                            lambda s, x: _already_logged(c, s, x), "stripe")
        except Exception as e:
            results["errors"].append(f"stripe: {e}")
        try:
            propose_and_log(lambda: propose_payouts(c, since_ts),
                            lambda s, x: _already_logged(c, s, x), "payout")
        except Exception as e:
            results["errors"].append(f"payout: {e}")
        try:
            propose_and_log(lambda: propose_paypal(c, since_date),
                            lambda s, x: _already_logged(c, s, x), "paypal")
        except Exception as e:
            results["errors"].append(f"paypal: {e}")
    return results
