import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import config

ROOT = Path(__file__).resolve().parents[2]  # prod container: / → /data
DB_PATH = Path(config.env("PLUSHBOARD_DB")
               or ROOT / "data" / "plushboard.db")

# §7 of DASHBOARD-PLAN.md, verbatim (+ IF NOT EXISTS for idempotent startup).
# Sources: plausible|gsc|mc|giphy|dataforseo|manual
DDL = """
CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  metric TEXT NOT NULL,
  key TEXT,
  value REAL,
  fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap ON snapshots(source, metric, key, fetched_at);

CREATE TABLE IF NOT EXISTS watermarks (source TEXT PRIMARY KEY, seen_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rule TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'info',
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  seen INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  cost REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  error TEXT,
  ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS manual_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  value REAL, note TEXT, ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  description TEXT,
  dare_increases INTEGER NOT NULL DEFAULT 1,  -- 1: grows with Dare (asset/expense), 0: grows with Avere (liability/revenue)
  created_at TEXT NOT NULL
);

-- sidebar grouping of accounts; icon is a lucide icon name
CREATE TABLE IF NOT EXISTS account_categories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  icon TEXT NOT NULL DEFAULT 'Landmark',
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

-- multi-leg double-entry: one header per real-world transaction, one leg per
-- touched account (the owner's ledger runs 2-5 legs per movement)
CREATE TABLE IF NOT EXISTS movements (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  description TEXT NOT NULL,
  currency TEXT NOT NULL,
  rate REAL,                     -- native→EUR rate when currency=USD
  source TEXT NOT NULL DEFAULT 'manual',
  external_id TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS movement_legs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  movement_id INTEGER NOT NULL REFERENCES movements(id) ON DELETE CASCADE,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  dare REAL NOT NULL DEFAULT 0,
  avere REAL NOT NULL DEFAULT 0,
  eur_amount REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  unit_price REAL NOT NULL,
  currency TEXT NOT NULL DEFAULT 'EUR',
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fx_rates (
  date TEXT PRIMARY KEY,
  rate REAL NOT NULL,
  fetched_at TEXT NOT NULL
);

-- quick-insert movement templates: legs reference accounts by ID (resolved
-- once at seed time — renames must not break macros), amounts are arithmetic
-- expressions over the macro's inputs; {name}/{eur} in the description
-- template get substituted at run time
CREATE TABLE IF NOT EXISTS movement_macros (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  description_template TEXT NOT NULL,
  inputs TEXT NOT NULL,  -- JSON [{name, kind: text|money_usd|money_eur}]
  legs TEXT NOT NULL,    -- JSON [{account_id, side, amount_expr, currency}]
  created_at TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")  # movement_legs ON DELETE CASCADE
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript(DDL)
        # migrations: CREATE IF NOT EXISTS can't add columns to existing tables
        for stmt in (
            "ALTER TABLE accounts ADD COLUMN category_id INTEGER REFERENCES account_categories(id)",
            "ALTER TABLE accounts ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE account_categories ADD COLUMN show_graph INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
        _seed_categories(c)
        # vendite split-off into its own category (2026-11-30); idempotent
        # so existing DBs get it too. Graphs are opt-in per category; only
        # Banche e vendite has one enabled.
        row = c.execute(
            "SELECT id FROM account_categories WHERE name='Vendite'").fetchone()
        if not row:
            c.execute("UPDATE account_categories SET sort_order=sort_order+1"
                      " WHERE sort_order>=1")
            cur = c.execute(
                "INSERT INTO account_categories(name, icon, sort_order, created_at)"
                " VALUES('Vendite','Store',1,?)", (engine_now(),))
            vendite = cur.lastrowid
        else:
            vendite = row["id"]
        for acc in ("Vendita (Stripe)", "Vendita (Paypal)"):
            c.execute("UPDATE accounts SET category_id=? WHERE name=?",
                      (vendite, acc))
        c.execute("UPDATE account_categories SET show_graph=1"
                  " WHERE name='Banche e vendite'")
        _seed_macros(c)


# the owner's grouping of the ledger accounts, seeded once (table empty) so a
# fresh/prod DB starts with it; accounts are assigned by name when present
CATEGORY_SEED = [
    ("Banche e vendite", "Landmark",
     ["Venture Capital", "Banca", "Banca (Stripe)", "Banca (PayPal)"]),
    ("Vendite", "Store", ["Vendita (Stripe)", "Vendita (Paypal)"]),
    ("Magazzino e costi", "Boxes", ["Magazzino", "Handling", "Costo del venduto"]),
    ("Campioni e IVA", "Receipt", ["Campioni", "IVA"]),
    ("Marketing", "TrendingUp", ["Marketing"]),
    ("Commissioni e spedizioni", "Truck", ["Commissioni", "Spedizione"]),
    ("Utile", "PiggyBank", ["Utile"]),
]


def _seed_categories(c) -> None:
    if c.execute("SELECT 1 FROM account_categories LIMIT 1").fetchone():
        return
    now = engine_now()
    for i, (name, icon, members) in enumerate(CATEGORY_SEED):
        cur = c.execute(
            "INSERT INTO account_categories(name, icon, sort_order, created_at)"
            " VALUES(?,?,?,?)", (name, icon, i, now))
        for j, acc in enumerate(members):
            c.execute(
                "UPDATE accounts SET category_id=?, sort_order=?"
                " WHERE name=? AND category_id IS NULL",
                (cur.lastrowid, j, acc))


def engine_now() -> str:
    from . import engine
    return engine.now_iso()


# the owner's quick-insert templates; seeded once (table empty); account
# names resolve to ids at seed time so later renames don't break them
MACRO_SEED = [
    ("Plush shipping", "{name} - x100 units",
     [{"name": "name", "kind": "text"}, {"name": "cost_usd", "kind": "money_usd"}],
     [("Magazzino", "dare", "cost_usd", "USD"), ("Banca", "avere", "cost_usd", "USD")]),
    ("Plush sample", "{name} - Sample GotGift",
     [{"name": "name", "kind": "text"}, {"name": "cost_usd", "kind": "money_usd"}],
     [("Campioni", "dare", "cost_usd", "USD"), ("Banca", "avere", "cost_usd", "USD")]),
    ("Plush Importing Fees", "{name}",
     [{"name": "name", "kind": "text"}, {"name": "cost_eur", "kind": "money_eur"}],
     [("Campioni", "dare", "cost_eur", "EUR"), ("Banca", "avere", "cost_eur", "EUR")]),
    ("Shipping invoice", "PosteItaliane Invoice",
     [{"name": "cost_eur", "kind": "money_eur"}],
     [("Spedizione", "dare", "cost_eur", "EUR"), ("Banca", "avere", "cost_eur", "EUR")]),
]


def _seed_macros(c) -> None:
    if c.execute("SELECT 1 FROM movement_macros LIMIT 1").fetchone():
        return
    names = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM accounts")}
    now = engine_now()
    for name, desc, inputs, legs in MACRO_SEED:
        resolved = [{"account_id": names[acc], "side": side,
                     "amount_expr": expr, "currency": cur}
                    for acc, side, expr, cur in legs if acc in names]
        if not resolved:
            continue  # e.g. a test DB without the ledger's accounts
        c.execute(
            "INSERT INTO movement_macros(name, description_template, inputs, legs,"
            " created_at) VALUES(?,?,?,?,?)",
            (name, desc, json.dumps(inputs), json.dumps(resolved), now))
