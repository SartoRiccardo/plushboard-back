#!/usr/bin/env python
"""Compare the raw BK@Transazioni CSV export against imported DB movements."""
import csv, sqlite3, sys
from datetime import datetime

CSV = sys.argv[1]
TOL = 0.01

def n(v):
    v = (v or "").replace("€", "").replace("\xa0", " ").strip()
    if not v or v == "-":
        return 0.0
    return float(v.replace(".", "").replace(",", "."))

def d(v):
    return datetime.strptime(v.strip(), "%d/%m/%Y").date().isoformat()

rows = []
with open(CSV, newline="", encoding="utf-8") as f:
    for i, r in enumerate(csv.reader(f), start=1):
        if i == 1 or not (r[1].strip() or r[7].strip()):
            continue
        rows.append(dict(excel_row=i, date=d(r[0]), conto=r[1].strip(),
                         dare=n(r[2]), avere=n(r[3]), valuta=r[4].strip(),
                         dare_eur=n(r[5]), avere_eur=n(r[6]), descr=r[7].strip()))

# same grouping rule as import_xlsx.py: accumulate until avere>0 and balanced
groups, grp, dare, avere = [], [], 0.0, 0.0
for r in rows:
    grp.append(r)
    dare += r["dare_eur"]; avere += r["avere_eur"]
    if avere > 0 and abs(dare - avere) <= TOL:
        groups.append(grp); grp, dare, avere = [], 0.0, 0.0

print(f"CSV legs: {len(rows)}, balanced groups: {len(groups)}, leftover legs: {len(grp)}")
if grp:
    for r in grp:
        print(f"  LEFTOVER row {r['excel_row']}: {r['date']} {r['conto']} "
              f"dare {r['dare_eur']:.2f} avere {r['avere_eur']:.2f} — {r['descr']}")

db = sqlite3.connect("data/plushboard.db")
db.row_factory = sqlite3.Row
moves = db.execute(
    "SELECT m.id, m.date, m.description, m.currency,"
    " SUM(CASE WHEN l.dare>0 THEN l.eur_amount ELSE 0 END) dare_sum,"
    " SUM(CASE WHEN l.avere>0 THEN l.eur_amount ELSE 0 END) avere_sum,"
    " COUNT(l.id) legs"
    " FROM movements m JOIN movement_legs l ON l.movement_id=m.id"
    " WHERE m.source='import' GROUP BY m.id ORDER BY m.date, m.id").fetchall()
print(f"DB import movements: {len(moves)}")

csv_sigs = sorted(
    (g[0]["date"], round(sum(x['dare_eur'] for x in g), 2),
     round(sum(x['avere_eur'] for x in g), 2)) for g in groups)
db_sigs = sorted((m["date"], round(m["dare_sum"], 2), round(m["avere_sum"], 2))
                 for m in moves)
only_csv = [s for s in csv_sigs if s not in db_sigs]
only_db = [s for s in db_sigs if s not in csv_sigs]
print(f"\nin CSV not in DB ({len(only_csv)}):")
for s in only_csv:
    g = next(g for g in groups if (g[0]['date'], round(sum(x['dare_eur'] for x in g),2),
             round(sum(x['avere_eur'] for x in g),2)) == s)
    print(f"  {s[0]}  dare {s[1]:>10.2f} avere {s[2]:>10.2f}  legs: "
          + " | ".join(f"{x['conto']}:{x['descr'][:30]}" for x in g))
print(f"\nin DB not in CSV ({len(only_db)}):")
for s in only_db:
    print(f"  {s[0]}  dare {s[1]:>10.2f} avere {s[2]:>10.2f}")

# per-account EUR sums: CSV vs DB
print("\nper-account EUR dare/avere sums (CSV vs DB):")
acc_csv = {}
for r in rows:
    a = acc_csv.setdefault(r["conto"], [0.0, 0.0])
    a[0] += r["dare_eur"]; a[1] += r["avere_eur"]
acc_db = {}
for r in db.execute(
    "SELECT a.name, SUM(CASE WHEN l.dare>0 THEN l.eur_amount ELSE 0 END) d,"
    " SUM(CASE WHEN l.avere>0 THEN l.eur_amount ELSE 0 END) v"
    " FROM movement_legs l JOIN accounts a ON a.id=l.account_id"
    " JOIN movements m ON m.id=l.movement_id WHERE m.source='import' GROUP BY a.name"):
    acc_db[r["name"]] = [r["d"], r["v"]]
for name in sorted(set(acc_csv) | set(acc_db)):
    cd = acc_csv.get(name, [0, 0]); bd = acc_db.get(name, [0, 0])
    flag = "  <-- MISMATCH" if abs(cd[0]-bd[0]) > TOL or abs(cd[1]-bd[1]) > TOL else ""
    print(f"  {name:<20} csv d{cd[0]:>10.2f} a{cd[1]:>10.2f}  "
          f"db d{bd[0]:>10.2f} a{bd[1]:>10.2f}{flag}")
