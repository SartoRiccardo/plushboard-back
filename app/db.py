import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "plushboard.db"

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
        ):
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
        _seed_categories(c)


# the owner's grouping of the ledger accounts, seeded once (table empty) so a
# fresh/prod DB starts with it; accounts are assigned by name when present
CATEGORY_SEED = [
    ("Banche e vendite", "Landmark",
     ["Venture Capital", "Banca", "Banca (Stripe)", "Banca (PayPal)",
      "Vendita (Stripe)", "Vendita (Paypal)"]),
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
