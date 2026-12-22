"""Fill a database with made-up demo data (fictional people, plans and balances).

  DATA_DIR=/tmp/rt-demo OWNERS="alex:Alex,sam:Sam" python3 demo_seed.py
  DATA_DIR=/tmp/rt-demo OWNERS="alex:Alex,sam:Sam" AUTH_DISABLED=1 python3 server.py
"""
import datetime as dt
import os
import random

from store import Store, configure_owners

configure_owners(os.environ.get("OWNERS", "alex:Alex,sam:Sam"))
data_dir = os.environ.get("DATA_DIR", "data")
os.makedirs(data_dir, exist_ok=True)
s = Store(os.path.join(data_dir, "retirement.sqlite3"))
if s.accounts():
    raise SystemExit("database already has accounts; point DATA_DIR at an empty folder")
from store import OWNERS  # noqa: E402

a, b = OWNERS[0], OWNERS[1 % len(OWNERS)]
random.seed(int(os.environ.get("DEMO_SEED", "5")))
today = dt.date.today()


def daily(acct_id, start_value, days, drift, vol, contrib_per_week):
    v = start_value
    for i in list(range(days - days % 7, 0, -7)) + [0]:  # weekly, ending today
        v = v * (1 + random.gauss(drift, vol)) + contrib_per_week
        s.set_balance(acct_id, (today - dt.timedelta(days=i)).isoformat(), int(v * 100), "simplefin")


k401 = s.upsert_simplefin_account("demo-1", "Big Brokerage Co", "ACME CORP 401(K) PLAN", "USD")
s.update_account(k401, owner=a, display_name="Acme Corp 401(k)")
daily(k401, 205_000, 900, 0.0012, 0.009, 260)

ira = s.upsert_simplefin_account("demo-2", "Index Funds Inc", "ROLLOVER IRA", "USD")
s.update_account(ira, owner=a, display_name="Rollover IRA")
daily(ira, 71_000, 900, 0.0012, 0.009, 0)

roth = s.upsert_simplefin_account("demo-3", "Index Funds Inc", "ROTH IRA", "USD")
s.update_account(roth, owner=b, display_name="Roth IRA")
daily(roth, 26_000, 600, 0.0012, 0.010, 55)

plan = s.add_upload_account("Plan Provider", "Example Co 403(b)", b)
v = 48_000.0
q_ends = []
d = dt.date(today.year - 2, 3, 31)
while d <= today:
    q_ends.append(d)
    m = d.month + 3
    y = d.year + (m > 12)
    m = m - 12 if m > 12 else m
    d = (dt.date(y, m % 12 + 1, 1) if m < 12 else dt.date(y + 1, 1, 1)) - dt.timedelta(days=1)
for qe in q_ends:
    v = v * (1 + random.gauss(0.017, 0.03)) + 1_400
    s.set_balance(plan, qe.isoformat(), int(v * 100), "statement", note="demo statement")

brk = s.upsert_simplefin_account("demo-4", "Big Brokerage Co", "INDIVIDUAL BROKERAGE", "USD")
s.set_balance(brk, today.isoformat(), 5_250_00, "simplefin")  # left unassigned: shows the "needs an owner" banner
print(f"demo data written to {data_dir}")
