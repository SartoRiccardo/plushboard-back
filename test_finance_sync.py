"""Finance sync daemon check (mocked Stripe/PayPal/receipt HTTP).
Run from backend/: .venv/bin/python test_finance_sync.py"""
import json
import tempfile
from pathlib import Path

from app import db, engine, finance, finance_sync
from app.sources import dataforseo  # noqa: F401  (registry import side effect)

db.DB_PATH = Path(tempfile.mkdtemp()) / "t.db"
db.init_db()

RECEIPT = ("<html>Mini Nareko × 1 $48.00 — Mini Kaguya × 2"
           " — Receipt from Sartouhou</html>")
CHARGE = {
    "id": "ch_test1",
    "status": "succeeded",
    "amount": 5997,
    "currency": "usd",
    "created": 1791209298,
    "metadata": {},
    "receipt_url": "https://pay.stripe.com/receipts/x",
    # expanded: net to balance 53.30 (Ko-fi app fee 3.70 + stripe fee 2.97)
    "balance_transaction": {"amount": 5330, "net": 5033,
                            "fee_details": [{"amount": 297}]},
}
KOFI = {
    "id": "ch_kofi1",
    "status": "succeeded",
    "amount": 3000,
    "currency": "usd",
    "created": 1791000000,
    "metadata": {"Ko-fi Transaction Id": "k1"},
    "receipt_url": "",
}

# --- mocks ---
PAYOUT = {"id": "po_1", "amount": 5000, "currency": "eur",
          "arrival_date": 1791209298, "status": "paid"}
PAYOUT_TXN = {"fee_details": [{"amount": 200}]}

def _fake_stripe_get(path, **params):
    if path == "/payouts":
        return {"data": [PAYOUT]}
    if path == "/balance/history":
        return {"data": [PAYOUT_TXN]}
    return {"data": [CHARGE, KOFI]}

finance_sync._stripe_get = _fake_stripe_get
finance_sync.httpx.get = lambda url, **kw: type(
    "R", (), {"status_code": 200, "text": RECEIPT, "json": lambda self: {}}
)()
finance_sync._paypal_token = lambda: "tok"
finance_sync.httpx.post = lambda *a, **kw: type(
    "R", (), {"status_code": 403, "json": lambda self: {}})()
finance.usd_rate = lambda c, date: 0.9


async def none():
    return None


# scheduler loop isn't running here; run_sync is sync
with db.db() as c:
    engine.set_setting(c, "store_urls", [])
    # products named like the receipt line items; both EUR (COGS books EUR)
    c.execute(
        "INSERT INTO products(name, unit_price, currency, created_at)"
        " VALUES('Mini Nareko', 12.15, 'EUR', ?)", (engine.now_iso(),))
    c.execute(
        "INSERT INTO products(name, unit_price, currency, created_at)"
        " VALUES('Mini Kaguya', 10.55, 'EUR', ?)", (engine.now_iso(),))
    engine.set_setting(c, "finance_accounts", {
        "stripe_dare": None, "stripe_avere": None, "paypal_dare": None,
        "paypal_avere": None})

# dry-run, unconfigured: both charges propose, nothing inserts
r = finance_sync.run_sync()
actions = r["actions"]
assert any("ch_test1" in a and "dry-run" in a for a in actions), actions
assert any("ch_kofi1" in a and "Ko-fi tip" in a for a in actions), actions
assert "Mini Nareko" in next(a for a in actions if "ch_test1" in a), actions
with db.db() as q:
    n = q.execute("SELECT COUNT(*) AS n FROM movements").fetchone()["n"]
assert n == 0, n

# configure accounts + turn dry-run off: run inserts real movements
with db.db() as c:
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(1,'Stripe',1,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(2,'Sales',0,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(3,'Ko-fi tips',0,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(4,'Commissioni',1,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(5,'Costo del venduto',1,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(6,'Magazzino',1,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(7,'Banca',1,?)", (engine.now_iso(),))
    c.execute("INSERT INTO accounts(id, name, dare_increases, created_at)"
              " VALUES(8,'Banca (Stripe)',1,?)", (engine.now_iso(),))
    engine.set_setting(c, "finance_accounts", {
        "stripe_dare": 1, "stripe_avere": 2, "paypal_dare": 1,
        "paypal_avere": 2})
    engine.set_setting(c, "finance_sync_dry_run", False)

r = finance_sync.run_sync()
with db.db() as q:
    n = q.execute("SELECT COUNT(*) AS n FROM movements").fetchone()["n"]
    heads = q.execute("SELECT id, description, currency, rate, source,"
                      " external_id FROM movements ORDER BY id").fetchall()
    legs = q.execute("SELECT m.external_id, l.account_id, l.dare, l.avere,"
                     " l.eur_amount FROM movement_legs l"
                     " JOIN movements m ON m.id=l.movement_id"
                     " ORDER BY m.id, l.id").fetchall()
assert n == 3, n  # sale + tip + payout
sale = heads[0]
assert sale["description"] == "Stripe sale — Mini Nareko + Mini Kaguya ×2", \
    sale["description"]
# mixed movement: header keeps the first leg's currency (EUR), rate is the
# PROVIDER-realized USD→EUR conversion (53.30 / 59.97), not the fx mock
assert sale["currency"] == "EUR" and abs(sale["rate"] - 0.888778) < 1e-6
assert sale["source"] == "stripe" and sale["external_id"] == "ch_test1"
# multi-product order: bank net + fees / Sales gross USD, plus COGS per
# product at unit_price × qty (Nareko ×1 = 12.15, Kaguya ×2 = 21.10)
sale_legs = [l for l in legs if l["external_id"] == "ch_test1"]
assert len(sale_legs) == 7, sale_legs
by_acc = {l["account_id"]: l for l in sale_legs}
assert by_acc[1]["dare"] == 50.33            # Banca (Stripe): bt.net (amount - fee)
assert by_acc[4]["dare"] == 2.97             # Commissioni (conversion + processing)
assert by_acc[2]["avere"] == 59.97           # Sales gross, native USD
assert abs(by_acc[2]["eur_amount"] - 53.30) < 0.01  # bt.amount: gross EUR
assert sum(l["dare"] for l in sale_legs if l["account_id"] == 5) == 33.25
assert sum(l["avere"] for l in sale_legs if l["account_id"] == 6) == 33.25
assert sum(l["eur_amount"] for l in sale_legs
           if l["account_id"] == 5) == 33.25   # COGS dare EUR: 12.15 + 10.55×2
assert sum(l["eur_amount"] for l in sale_legs
           if l["account_id"] == 6) == 33.25   # Magazzino avere EUR
eur_dare = by_acc[1]["eur_amount"] + by_acc[4]["eur_amount"]
assert abs(eur_dare - by_acc[2]["eur_amount"]) < 0.01
tip = heads[1]
assert tip["description"] == "Ko-fi tip" and tip["external_id"] == "ch_kofi1"
tip_legs = [l for l in legs if l["external_id"] == "ch_kofi1"]
assert {l["account_id"] for l in tip_legs} == {1, 2}
# payout: dare Banca net + Commissioni fee / avere Banca (Stripe) gross
po_legs = [l for l in legs if l["external_id"] == "po_1"]
assert len(po_legs) == 3, po_legs
by = {l["account_id"]: l for l in po_legs}
assert by[7]["dare"] == 48.0 and by[4]["dare"] == 2.0 and by[8]["avere"] == 50.0

# dedupe: second run logs nothing new
r = finance_sync.run_sync()
with db.db() as q:
    n = q.execute("SELECT COUNT(*) AS n FROM movements").fetchone()["n"]
assert n == 3, n

# paypal booking takes the fee: dare net + Commissioni fee / avere gross
with db.db() as c:
    accounts = engine.get_setting(c, "finance_accounts", {})
    finance_sync._log_proposed(c, {
        "source": "paypal", "external_id": "pp_1", "date": "2026-11-01",
        "amount": 60.0, "currency": "USD", "kind": "sale",
        "fee": 2.48, "products": [("Mini Kaguya", 2)], "subject": "",
    }, accounts, False)
    legs = c.execute("SELECT l.account_id, l.dare, l.avere FROM movement_legs l"
                     " JOIN movements m ON m.id=l.movement_id"
                     " WHERE m.external_id='pp_1'").fetchall()
by = {l["account_id"]: dict(l) for l in legs}
assert len(legs) == 5, legs   # net + fee / gross, + COGS ×2 (10.55 EUR @ 0.9)
assert by[1]["dare"] == 57.52            # PayPal balance net
assert by[4]["dare"] == 2.48             # Commissioni
assert by[2]["avere"] == 60.0            # Sales gross
assert by[5]["dare"] == 23.44 and by[6]["avere"] == 23.44   # 10.55/0.9 × 2

print("finance sync ok")
