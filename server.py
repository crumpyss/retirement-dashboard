"""Retirement dashboard: a view per owner plus a Combined view of every retirement account.

Balances come from SimpleFIN Bridge (read-only access URL, synced once a day by a systemd
timer running `server.py sync`) or from uploaded statements (for accounts SimpleFIN can't reach).
No bank or brokerage password is ever stored. Standard library only.

  python3 server.py           # web server
  python3 server.py sync      # one SimpleFIN sync (the daily timer runs this)
"""

from __future__ import annotations

import datetime as dt
import email.parser
import email.policy
import hashlib
import html
import json
import mimetypes
import os
import secrets
import sys
import time
import traceback
import urllib.parse
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import auth  # noqa: E402
import simplefin  # noqa: E402
import statement  # noqa: E402
import store as store_mod  # noqa: E402
from store import (OWNER_LABELS, OWNERS, Store, account_label, carry_forward, fmt_cents,  # noqa: E402
                   parse_amount, parse_date)

PUBLIC_DIR = os.path.join(BASE_DIR, "public")
VIEWS: list[str] = []
VIEW_LABELS: dict[str, str] = {}


def apply_owners(spec: str) -> None:
    store_mod.configure_owners(spec)
    VIEWS[:] = ["combined"] + list(OWNERS)
    VIEW_LABELS.clear()
    VIEW_LABELS.update({"combined": "Combined", **{o: OWNER_LABELS[o] for o in OWNERS}})


apply_owners(os.environ.get("OWNERS", ""))
MANUAL_SYNC_MIN_GAP = 3600       # Bridge allows ~24 requests/day; keep the button well under that
STALE_DAYS = {"simplefin": 4, "upload": 100}  # statements are monthly/quarterly
MAX_BODY = 24 * 1024 * 1024  # several statements per upload; give your reverse proxy a limit above this
MAX_FILES = 60


# -- config ---------------------------------------------------------------
def load_dotenv(path: str) -> None:
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


class Config:
    def __init__(self) -> None:
        load_dotenv(os.path.join(BASE_DIR, ".env"))
        e = os.environ.get
        self.data_dir = e("DATA_DIR", os.path.join(BASE_DIR, "data"))
        self.bind = e("BIND", "127.0.0.1")
        self.port = int(e("PORT", "8090"))
        self.public_url = e("PUBLIC_URL", f"http://127.0.0.1:{self.port}").rstrip("/")
        self.session_secret = e("SESSION_SECRET", "")
        self.oidc_issuer = e("OIDC_ISSUER", "")
        self.oidc_client_id = e("OIDC_CLIENT_ID", "")
        self.oidc_client_secret = e("OIDC_CLIENT_SECRET", "")
        self.allowed_groups = [g.strip() for g in e("ALLOWED_GROUPS", "").split(",") if g.strip()]
        apply_owners(e("OWNERS", ""))
        self.sync_time = e("SYNC_TIME_LABEL", "once a day")
        # Only for testing on a laptop: refused unless the server listens on loopback.
        self.auth_disabled = e("AUTH_DISABLED", "") == "1" and self.bind in ("127.0.0.1", "::1", "localhost")
        self.db_path = os.path.join(self.data_dir, "retirement.sqlite3")
        self.statements_dir = os.path.join(self.data_dir, "statements")
        self.access_path = os.path.join(self.data_dir, "simplefin-access")

    @property
    def oidc_ready(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret and len(self.session_secret) >= 32)


# -- sync -----------------------------------------------------------------
def run_sync(store: Store, cfg: Config, trigger: str, only: str | None = None) -> tuple[bool, str]:
    """One SimpleFIN sync run."""
    access = simplefin.load_access_url(cfg.access_path)
    if not access:
        return False, "SimpleFIN isn't connected yet."
    run = store.start_sync(trigger)
    ok, seen, parts = True, 0, []
    if access:
        try:
            res = simplefin.fetch_accounts(access)
            skipped = [a for a in res.accounts if store.is_ignored("simplefin", a.sf_id)]
            res.accounts = [a for a in res.accounts if not store.is_ignored("simplefin", a.sf_id)]
            for a in res.accounts:
                acct_id = store.upsert_simplefin_account(a.sf_id, a.institution, a.name, a.currency)
                store.set_balance(acct_id, a.balance_date, a.balance_cents, "simplefin")
            seen += len(res.accounts)
            msg = f"SimpleFIN: {len(res.accounts)} account(s) updated" + (f", {len(skipped)} deleted one(s) skipped." if skipped else ".")
            if res.messages:
                msg += " SimpleFIN says: " + " | ".join(res.messages)
            parts.append(msg)
        except simplefin.SimpleFINError as exc:
            ok = False
            parts.append(f"SimpleFIN failed: {exc}")
        except Exception as exc:  # never log the access URL
            ok = False
            parts.append(f"SimpleFIN failed: unexpected {type(exc).__name__}")
    message = " ".join(parts)
    store.finish_sync(run, ok, seen, message)
    return ok, message


# -- view model -----------------------------------------------------------
def view_accounts(store: Store, view: str) -> list:
    accts = [a for a in store.accounts(include_hidden=False) if a["owner"]]
    if view in OWNERS:
        accts = [a for a in accts if a["owner"] == view]
    return accts


def color_slots(store: Store) -> dict[int, int]:
    """Color follows the account, not its rank: slot = position among all accounts by id."""
    ids = sorted(a["id"] for a in store.accounts())
    return {aid: (i % 8) + 1 for i, aid in enumerate(ids)}


def series_payload(store: Store, view: str) -> dict:
    accts = view_accounts(store, view)
    slots = color_slots(store)
    dates, aligned = carry_forward(store.daily_series([a["id"] for a in accts]))
    return {
        "view": view,
        "dates": dates,
        "accounts": [{
            "id": a["id"], "label": account_label(a), "institution": a["institution"],
            "owner": OWNER_LABELS[a["owner"]], "slot": slots[a["id"]], "values": aligned[a["id"]],
        } for a in accts],
    }


def latest(store: Store, acct_id: int) -> tuple[int | None, str | None, str | None]:
    pts = store.daily_series([acct_id]).get(acct_id) or []
    if not pts:
        return None, None, None
    d, c = pts[-1]
    src = next((b["source"] for b in store.balances(acct_id) if b["as_of"] == d), None)
    return c, d, src


def latest_total(store: Store, accts: list) -> int | None:
    """Sum of every account's most recent balance, whatever its date (None if none has one)."""
    series = store.daily_series([a["id"] for a in accts])
    vals = [pts[-1][1] for pts in series.values() if pts]
    return sum(vals) if vals else None


def change_since(store: Store, accts: list, on: str) -> tuple[int, int, int, int] | None:
    """Like-for-like change from `on` to now: (change, base, accounts compared, accounts with a balance).
    An account with no balance on or before `on` is left out of both sides, so a newly added
    account's first balance never shows up as a gain."""
    series = store.daily_series([a["id"] for a in accts])
    delta = base = used = have = 0
    for pts in series.values():
        if not pts:
            continue
        have += 1
        old = [c for d, c in pts if d <= on]
        if old:
            used += 1
            base += old[-1]
            delta += pts[-1][1] - old[-1]
    return (delta, base, used, have) if used else None


MILESTONES = [c * 100 for c in (50_000, 100_000, 250_000, 500_000, 750_000, 1_000_000, 1_500_000, 2_000_000,
                                 2_500_000, 3_000_000, 4_000_000, 5_000_000, 7_500_000, 10_000_000)]


def total_series(store: Store, accts: list) -> list[tuple[str, int]]:
    """(date, total) using each account's carried-forward balance; dates before any balance are skipped."""
    dates, aligned = carry_forward(store.daily_series([a["id"] for a in accts]))
    out = []
    for i, d in enumerate(dates):
        vals = [v[i] for v in aligned.values() if v[i] is not None]
        if vals:
            out.append((d, sum(vals)))
    return out


def period_ends(store: Store, accts: list, step: str = "month") -> tuple[list[str], dict[int, list[int | None]]]:
    """Every calendar month (or quarter/year) end from the first balance to today, with each
    account's carried-forward balance at that end (None before its first balance). The last
    period is the current one and uses today's balances."""
    series = store.daily_series([a["id"] for a in accts])
    firsts = [pts[0][0] for pts in series.values() if pts]
    if not firsts:
        return [], {}
    today = dt.date.today()
    y, m = int(min(firsts)[:4]), int(min(firsts)[5:7])
    labels, ends = [], []
    while (y, m) <= (today.year, today.month):
        nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
        end_d = min(nxt - dt.timedelta(days=1), today)
        if step == "month" or (step == "quarter" and (m % 3 == 0 or (y, m) == (today.year, today.month))) or \
                (step == "year" and (m == 12 or (y, m) == (today.year, today.month))):
            labels.append(f"{y}-{m:02d}" if step != "year" else str(y))
            ends.append(end_d.isoformat())
        y, m = nxt.year, nxt.month
    vals: dict[int, list[int | None]] = {}
    for aid, pts in series.items():
        out, i, last = [], 0, None
        for e in ends:
            while i < len(pts) and pts[i][0] <= e:
                last = pts[i][1]
                i += 1
            out.append(last)
        vals[aid] = out
    return labels, vals


def like_for_like(vals: dict[int, list[int | None]], i0: int, i1: int) -> tuple[int, int] | None:
    """(change, base) between two period ends, counting only accounts with a balance at both."""
    pairs = [(v[i0], v[i1]) for v in vals.values() if v[i0] is not None and v[i1] is not None]
    if not pairs:
        return None
    return sum(b - a for a, b in pairs), sum(a for a, _ in pairs)


def monthly_changes(store: Store, accts: list) -> list[tuple[str, int]]:
    labels, vals = period_ends(store, accts, "month")
    out = []
    for k in range(1, len(labels)):
        ch = like_for_like(vals, k - 1, k)
        if ch is not None:
            out.append((labels[k], ch[0]))
    return out


def period_totals(store: Store, accts: list, step: str) -> list[tuple[str, int | None, tuple[int, int] | None]]:
    """(label, total at period end, like-for-like change vs previous period)."""
    labels, vals = period_ends(store, accts, step)
    out = []
    for k, lab in enumerate(labels):
        present = [v[k] for v in vals.values() if v[k] is not None]
        out.append((lab, sum(present) if present else None, like_for_like(vals, k - 1, k) if k else None))
    return out


def compute_stats(store: Store, accts: list) -> dict | None:
    """Plain arithmetic on balances. 'Change' includes contributions: it is not an investment return.
    Changes are like-for-like: an account only counts once it has a balance at the earlier point."""
    ts = total_series(store, accts)
    if not ts:
        return None
    today = dt.date.today()
    last_v = latest_total(store, accts)
    st: dict = {"since": ts[0][0], "latest": last_v, "n_points": len(ts)}
    ytd = change_since(store, accts, dt.date(today.year - 1, 12, 31).isoformat())
    st["ytd"] = (ytd[0], ytd[0] / ytd[1] * 100 if ytd[1] else None, ytd[2], ytd[3]) if ytd else None
    hi_d, hi_v = max(ts, key=lambda p: (p[1], p[0]))
    st["ath"] = (hi_v, hi_d, (last_v - hi_v) / hi_v * 100 if hi_v else 0.0)
    changes = monthly_changes(store, accts)
    changes = changes[-12:]
    if changes:
        st["avg_month"] = sum(c for _, c in changes) / len(changes)
        st["best"] = max(changes, key=lambda c: c[1])
        st["worst"] = min(changes, key=lambda c: c[1])
        st["n_months"] = len(changes)
    nxt = next((m for m in MILESTONES if m > last_v), None)
    if nxt is not None:
        st["milestone"] = nxt
        pace = st.get("avg_month") or 0
        if pace > 0 and enough_history(st):  # don't extrapolate from one or two balances
            months_needed = (nxt - last_v) / pace
            if months_needed <= 600:
                eta = today + dt.timedelta(days=int(months_needed * 30.44))
                st["milestone_eta"] = eta.strftime("%b %Y")
        st["milestone_pct"] = last_v / nxt * 100
    return st


def enough_history(st: dict) -> bool:
    """Pace and month rankings need real data: 3+ months and 3+ dated balances (a single
    statement carried forward over months would otherwise look like flat 'months')."""
    return st.get("n_months", 0) >= 3 and st.get("n_points", 0) >= 3


def month_label(ym: str) -> str:
    return dt.date(int(ym[:4]), int(ym[5:7]), 1).strftime("%b %Y")


def render_stats(st: dict | None) -> str:
    if not st:
        return ""
    def signed(c: float) -> str:
        c = int(round(c))
        return ("+" if c >= 0 else "−") + fmt_cents(abs(c))
    def tone(c: float) -> str:
        return "pos" if c >= 0 else "neg"
    tiles = []
    if st.get("ytd"):
        c, pct, used, have = st["ytd"]
        sub = f"{pct:+.1f}% since Dec 31" if pct is not None else "since Dec 31"
        if used < have:
            sub += f" · {used} of {have} accounts"
        tiles.append(("Year to date", signed(c), sub, tone(c)))
    else:
        tiles.append(("Year to date", "—", "needs a balance from last year", ""))
    if "avg_month" in st and enough_history(st):
        tiles.append(("Monthly pace", signed(st["avg_month"]) + "/mo",
                      f"average over the last {st['n_months']} month{'s' if st['n_months'] != 1 else ''}", tone(st["avg_month"])))
    hv, hd, off = st["ath"]
    tiles.append(("All-time high", fmt_cents(hv),
                  ("at the high now" if off >= -0.05 else f"{off:.1f}% below, set {nice_date(hd)}"), "gold" if off >= -0.05 else ""))
    if "best" in st and enough_history(st) and st["best"][1] != st["worst"][1]:
        tiles.append(("Best month", signed(st["best"][1]), month_label(st["best"][0]), tone(st["best"][1])))
        tiles.append(("Toughest month", signed(st["worst"][1]), month_label(st["worst"][0]), tone(st["worst"][1])))
    if "milestone" in st:
        eta = st.get("milestone_eta")
        sub = f"{st['milestone_pct']:.0f}% there" + (f" · about {eta} at this pace" if eta else "")
        tiles.append(("Next milestone", fmt_cents(st["milestone"]).replace(".00", ""), sub, "gold"))
        prog = max(0, min(100, int(st["milestone_pct"])))
    else:
        prog = None
    html_tiles = []
    for label, value, sub, cls in tiles:
        bar = ""
        if label == "Next milestone" and prog is not None:
            bar = (f'<span class="meter" role="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{prog}" '
                   f'aria-label="Progress to next milestone"><span class="m{prog // 5 * 5}"></span></span>')
        html_tiles.append(f'<div class="stat {cls}"><span class="stat-l">{esc(label)}</span>'
                          f'<span class="stat-v">{esc(value)}</span>{bar}<span class="stat-s">{esc(sub)}</span></div>')
    return (f'<section class="stats" aria-label="Stats">{"".join(html_tiles)}</section>'
            f'<p class="fine">Changes include contributions, so they are not investment returns, and only compare accounts that had a balance at both points. '
            f'Tracking since {nice_date(st["since"])}. Milestone dates are a straight-line guess from the monthly pace.</p>')


# -- HTML -----------------------------------------------------------------
def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def days_ago(iso: str | None) -> int | None:
    if not iso:
        return None
    return (dt.date.today() - dt.date.fromisoformat(iso[:10])).days


def nice_date(iso: str | None) -> str:
    if not iso:
        return "—"
    d = dt.date.fromisoformat(iso[:10])
    return d.strftime("%b %-d, %Y")


def page(title: str, body: str, *, user: auth.User | None, csrf: str, nav: str = "", flash: str = "",
         flash_kind: str = "info", scripts: str = "") -> bytes:
    tabs = "".join(
        f'<a href="/view/{v}" class="tab{" on" if nav == v else ""}">{VIEW_LABELS[v]}</a>' for v in VIEWS)
    tabs += f'<a href="/stats" class="tab{" on" if nav == "stats" else ""}">Stats</a>'
    tabs += f'<a href="/calc" class="tab{" on" if nav == "calc" else ""}">Calculator</a>'
    tabs += f'<a href="/accounts" class="tab{" on" if nav == "accounts" else ""}">Accounts</a>'
    tabs += f'<a href="/settings" class="tab{" on" if nav == "settings" else ""}">Connections</a>'
    who = ""
    if user:
        who = (f'<form method="post" action="/auth/logout" class="who"><span>{esc(user.name)}</span>'
               f'<input type="hidden" name="csrf" value="{esc(csrf)}"><button class="link">Sign out</button></form>')
    fl = f'<div class="flash {esc(flash_kind)}" role="status">{esc(flash)}</div>' if flash else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} · Retirement</title><link rel="stylesheet" href="/static/style.css">
<link rel="icon" href="/static/favicon.svg?v=2" type="image/svg+xml"></head>
<body><header class="top"><div class="bar"><a href="/" class="brand"><img src="/static/icon.svg" alt="" width="26" height="26">Retirement</a>{who}</div>
<nav class="tabs">{tabs}</nav></header><main>{fl}{body}</main>
<script src="/static/app.js" defer></script>{scripts}</body></html>""".encode()


def csrf_field(csrf: str) -> str:
    return f'<input type="hidden" name="csrf" value="{esc(csrf)}">'


def owner_select(name: str, current: str, allow_blank: bool = True) -> str:
    opts = [("", "Choose…")] if allow_blank else []
    opts += [(o, OWNER_LABELS[o]) for o in OWNERS]
    inner = "".join(f'<option value="{o}"{" selected" if o == current else ""}>{esc(l)}</option>' for o, l in opts)
    return f'<select name="{name}" required>{inner}</select>'


def source_badge(acct) -> str:
    if acct["source"] == "simplefin":
        return '<span class="badge">SimpleFIN</span>'
    return '<span class="badge up">Statement</span>'


def render_dashboard(store: Store, cfg: Config, view: str, user, csrf: str, flash: str = "") -> bytes:
    accts = view_accounts(store, view)
    slots = color_slots(store)
    today = dt.date.today()
    total_now = latest_total(store, accts)
    m1 = change_since(store, accts, (today - dt.timedelta(days=30)).isoformat())
    y1 = change_since(store, accts, (today - dt.timedelta(days=365)).isoformat())

    def delta(ch, label: str) -> str:
        if ch is None:
            return f'<span class="chip flat"><span class="chip-l">{label}</span> not enough history</span>'
        d, base, used, have = ch
        pct = f" {d / base * 100:+.1f}%" if base else ""
        part = f' <span class="chip-l">· {used} of {have} accts</span>' if used < have else ""
        arrow, cls, sign = ("▲", "up", "+") if d >= 0 else ("▼", "down", "−")
        return (f'<span class="chip {cls}"><span class="chip-l">{label}</span> <span aria-hidden="true">{arrow}</span> '
                f'<b>{sign}{fmt_cents(abs(d))}</b>{pct}{part}</span>')

    rows, stale_any = [], False
    for a in accts:
        c, d, src = latest(store, a["id"])
        age = days_ago(d)
        stale = age is None or age > STALE_DAYS[a["source"]]
        stale_any |= stale
        warn = ""
        if c is None:
            warn = '<span class="warn">No balance yet</span>'
        elif stale:
            warn = f'<span class="warn">{age} days old</span>'
        action = (f'<a class="btn small" href="/account/{a["id"]}#upload">Upload statement</a>'
                  if a["source"] == "upload" else "")
        rows.append(f"""<tr>
<td><span class="sw s{slots[a['id']]}" aria-hidden="true"></span><a href="/account/{a['id']}">{esc(account_label(a))}</a>
<div class="muted">{esc(a['institution'])} · {source_badge(a)}{'' if view != 'combined' else ' · ' + esc(OWNER_LABELS[a['owner']])}</div>
{action.replace('class="btn small"', 'class="btn small mob"')}</td>
<td class="num">{fmt_cents(c)}<div class="muted">{nice_date(d)} {warn}</div></td>
<td class="act">{action}</td></tr>""")

    unassigned = [a for a in store.accounts(include_hidden=False) if not a["owner"]]
    banner = ""
    if unassigned:
        items = "".join(f'<li><a href="/account/{a["id"]}">{esc(a["institution"])} · {esc(account_label(a))}</a></li>'
                        for a in unassigned)
        banner = (f'<div class="flash warn"><b>{len(unassigned)} account(s) need an owner</b> before they count '
                  f'in any total. Pick {" or ".join(OWNER_LABELS[o] for o in OWNERS)} (or hide it if it isn\'t a retirement '
                  f'account):<ul>{items}</ul></div>')
    runs = store.sync_runs(1)
    if runs and not runs[0]["ok"]:
        banner += f'<div class="flash err">Last SimpleFIN sync failed: {esc(runs[0]["message"])} <a href="/settings">Details</a></div>'
    elif runs and "SimpleFIN says" in (runs[0]["message"] or ""):
        banner += f'<div class="flash warn">{esc(runs[0]["message"])}</div>'

    if not accts:
        empty_msg = (f"No accounts are assigned to {OWNER_LABELS[view]} yet." if view in OWNERS
                     else "No accounts yet.")
        table = (f'<p class="empty">{empty_msg} <a href="/accounts">Add an account</a> or assign an owner to one '
                 f'on the Accounts page.</p>')
        chart = ""
    else:
        table = f"""<table class="accts"><thead><tr><th>Account</th><th class="num">Balance</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody><tfoot><tr><td>Total</td><td class="num">{fmt_cents(total_now)}</td><td></td></tr></tfoot></table>"""
        chart = f"""<section class="card chart-card">
<div class="chart-head"><h2>Balance over time</h2>
<div class="ranges" role="group" aria-label="Time range"><button data-range="180">6M</button><button data-range="365" class="on">1Y</button><button data-range="1825">5Y</button><button data-range="0">All</button></div></div>
<div id="chart" class="chart" data-view="{esc(view)}" role="img" aria-label="Stacked balances over time; the table below lists every account"></div>
<div id="legend" class="legend"></div></section>"""

    tiles = ""
    if view == "combined" and accts:
        t = []
        for o in OWNERS:
            mine = [a for a in accts if a["owner"] == o]
            v = latest_total(store, mine)
            share = (f"{v / total_now * 100:.0f}% of total" if v is not None and total_now
                     else "no balance yet" if mine else "no accounts yet")
            t.append(f'<a class="tile" href="/view/{o}"><span class="tile-l">{esc(OWNER_LABELS[o])}</span>'
                     f'<span class="tile-v">{fmt_cents(v) if v is not None else "—"}</span>'
                     f'<span class="tile-s">{share} · {len(mine)} account{"s" if len(mine) != 1 else ""}</span></a>')
        tiles = f'<div class="tiles">{"".join(t)}</div>'
    count_attr = f' data-count="{total_now}"' if total_now is not None else ""
    hero = f"""<section class="hero"><div class="hero-glow" aria-hidden="true"></div>
<div class="label">{esc(VIEW_LABELS[view])} · total retirement</div>
<div class="big"{count_attr}>{fmt_cents(total_now) if total_now is not None else '—'}</div>
<div class="deltas">{delta(m1, '30 days')}{delta(y1, '1 year')}</div>
{'<div class="hero-note">Some balances are old; the total uses each account’s latest known balance.</div>' if stale_any and accts else ''}
</section>{tiles}"""
    stats = render_stats(compute_stats(store, accts)) if accts else ""
    body = banner + hero + stats + chart + f'<section class="card">{table}</section>'
    return page(VIEW_LABELS[view], body, user=user, csrf=csrf, nav=view, flash=flash)


def bar_chart(changes: list[tuple[str, int]], W: int = 720, H: int = 220, cls: str = "") -> str:
    """Monthly change bars (server-rendered SVG, no inline styles). Green up, red down, each with a
    tooltip; values are also in the table below, so color is never the only carrier."""
    if not changes:
        return '<p class="empty">Needs at least two months of balances.</p>'
    pad_l, pad_b, pad_t = 66, 24, 10
    mx = max(abs(c) for _, c in changes) or 1
    iw, ih = W - pad_l - 8, H - pad_b - pad_t
    zero = pad_t + ih / 2
    bw = iw / len(changes)
    parts = [f'<svg viewBox="0 0 {W} {H}" class="bars {cls}" role="img" aria-label="Change in balance by month">',
             f'<line x1="{pad_l}" x2="{W - 8}" y1="{zero:.1f}" y2="{zero:.1f}" class="zero"/>']
    for frac in (1, -1):
        y = zero - frac * ih / 2
        parts.append(f'<line x1="{pad_l}" x2="{W - 8}" y1="{y:.1f}" y2="{y:.1f}" class="gridline"/>'
                     f'<text x="{pad_l - 6}" y="{y + 4:.1f}" class="axis" text-anchor="end">'
                     f'{"+" if frac > 0 else "−"}{fmt_cents(mx).split(".")[0]}</text>')
    for k, (ym, c) in enumerate(changes):
        h = abs(c) / mx * (ih / 2)
        x = pad_l + k * bw + max(1.0, bw * 0.15)
        w = max(2.0, bw * 0.7)
        y = zero - h if c >= 0 else zero
        sign = "+" if c >= 0 else "−"
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{max(h, 1):.1f}" rx="2" '
                     f'class="{"pos" if c >= 0 else "neg"}"><title>{month_label(ym)}: {sign}{fmt_cents(abs(c))}</title></rect>')
        if k == 0 or k == len(changes) - 1 or (len(changes) > 6 and ym.endswith("-01") and 3 <= k <= len(changes) - 4):
            parts.append(f'<text x="{x + w / 2:.1f}" y="{H - 6}" class="axis" text-anchor="middle">'
                         f'{dt.date(int(ym[:4]), int(ym[5:]), 1).strftime("%b %y")}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render_calc_page(store: Store, view: str, user, csrf: str) -> bytes:
    accts = view_accounts(store, view)
    total = latest_total(store, accts) or 0
    switch = "".join(f'<a href="/calc?view={v}" class="seg{" on" if v == view else ""}">{VIEW_LABELS[v]}</a>' for v in VIEWS)
    dollars = f"{total / 100:.0f}"
    # For "estimated savings": average like-for-like monthly change and the balance it applied to, last 12 months.
    labels, vals = period_ends(store, accts, "month")
    pairs = [like_for_like(vals, k - 1, k) for k in range(max(1, len(labels) - 12), len(labels))]
    pairs = [x for x in pairs if x and x[1] > 0]
    n_points = len(total_series(store, accts))
    hist_attrs = ""
    if len(pairs) >= 6 and n_points >= 6:
        avg_ch = sum(c for c, _ in pairs) / len(pairs) / 100
        avg_base = sum(b for _, b in pairs) / len(pairs) / 100
        hist_attrs = f' data-hist-change="{avg_ch:.0f}" data-hist-base="{avg_base:.0f}" data-hist-months="{len(pairs)}"'

    def num(name, label, value, step="1", unit="", hint="", minv="0", maxv=""):
        mx = f' max="{maxv}"' if maxv else ""
        u = f'<span class="unit">{unit}</span>' if unit else ""
        h = f'<span class="hint">{hint}</span>' if hint else ""
        return (f'<label>{label}<span class="in-unit"><input type="number" name="{name}" value="{value}" step="{step}" '
                f'min="{minv}"{mx} inputmode="decimal">{u}</span>{h}</label>')

    body = f"""<h1>Retirement calculator</h1><nav class="segs" aria-label="Whose money">{switch}</nav>
<div class="calc" id="calc" data-view="{esc(view)}" data-balance="{dollars}"{hist_attrs}>
<form class="card calc-in" id="calc-form" autocomplete="off">
<h2>Your numbers</h2>
<div class="calc-grid">
{num("balance", "Saved now", dollars, "1000", "$", f"{esc(VIEW_LABELS[view])} total from this page")}
{num("age", "Age now", "45", "1", "", "the older of you" if view == "combined" else "", "18", "90")}
{num("retire", "Retire at", "65", "1", "", "", "30", "90")}
{num("until", "Plan until age", "95", "1", "", "longer is safer", "60", "110")}
</div>
<fieldset class="save-mode"><legend>How you save now</legend>
{'<label class="check"><input type="radio" name="mode" value="hist" checked> From my history</label>' if hist_attrs else ''}
<label class="check"><input type="radio" name="mode" value="pct"{'' if hist_attrs else ' checked'}> Percent of pay</label>
<label class="check"><input type="radio" name="mode" value="usd"> Dollars per month</label></fieldset>
<div class="calc-grid mode-pct">
{num("salary", "Household pay per year", "120000", "1000", "$", "before tax")}
{num("youpct", "You put in", "10", "0.5", "% of pay")}
{num("matchpct", "Employer adds", "4", "0.5", "% of pay", "match + any profit sharing")}
<div class="derived" id="derived-contrib" aria-live="polite"></div>
</div>
<div class="calc-grid mode-usd">
{num("contrib", "Saving per month", "1500", "50", "$", "you + employer, in today's dollars")}
</div>
<div class="hist-est" id="hist-est"></div>
<div class="calc-grid">
{num("spend", "Spending in retirement", "6000", "100", "$/mo", "today's dollars")}
{num("ss", "Social Security", "2500", "100", "$/mo", "your estimate (ssa.gov), today's dollars")}
{num("ssage", "Social Security from age", "67", "1", "", "", "62", "70")}
{num("other", "Other income in retirement", "0", "100", "$/mo", "pension, rental… today's dollars")}
</div>
<details class="calc-adv"><summary>Market assumptions</summary><div class="calc-grid">
{num("ret", "Return before retiring", "6.5", "0.1", "%/yr", "average yearly return before inflation")}
{num("retlate", "Return after retiring", "5", "0.1", "%/yr", "usually lower: safer mix")}
{num("infl", "Inflation", "2.5", "0.1", "%/yr")}
{num("vol", "Ups and downs (volatility)", "12", "1", "%", "yearly swing; ~15 stocks-heavy, ~8 balanced")}
</div></details>
<p class="calc-actions"><button type="button" class="btn ghost" id="calc-reset">Reset</button>
<span class="muted small">Your inputs are remembered on this device only.</span></p>
</form>
<section class="calc-out" aria-live="polite">
<div class="verdict" id="calc-verdict"></div>
<section class="card"><h2>Can you retire at…</h2><p class="muted small">Chance the money lasts to your plan-until age, at your current savings, for each retirement age.</p>
<div class="ladder" id="calc-ladder"></div></section>
<div class="stats calc-tiles" id="calc-tiles"></div>
<section class="card"><div class="chart-head"><h2>Money over time</h2><span class="muted small">today's dollars</span></div>
<div class="chart calc-chart" id="calc-chart" role="img" aria-label="Projected balance by age: middle outcome with the range between bad and good markets"></div>
<div class="legend" id="calc-legend"></div></section>
<section class="card" id="calc-plan"></section>
</section></div>
<p class="fine">A planning sketch, not financial advice. Everything is in today's dollars (returns minus inflation). The chance figures come
from 1,000 simulated markets with random yearly returns around your averages; real markets, taxes, fees and required
withdrawals aren't modelled. Social Security and spending are treated as rising with inflation.</p>"""
    return page("Calculator", body, user=user, csrf=csrf, nav="calc",
                scripts='<script src="/static/calc.js" defer></script>')


def render_stats_page(store: Store, view: str, user, csrf: str) -> bytes:
    accts = view_accounts(store, view)
    switch = "".join(f'<a href="/stats?view={v}" class="seg{" on" if v == view else ""}">{VIEW_LABELS[v]}</a>' for v in VIEWS)
    head = f'<h1>Stats</h1><nav class="segs" aria-label="Whose accounts">{switch}</nav>'
    st = compute_stats(store, accts) if accts else None
    if not st:
        body = head + '<p class="empty">No balances in this view yet.</p>'
        return page("Stats", body, user=user, csrf=csrf, nav="stats")
    today = dt.date.today()
    total = st["latest"]
    signed = lambda c: ("+" if c >= 0 else "−") + fmt_cents(abs(int(round(c))))
    tone = lambda c: "pos" if c >= 0 else "neg"
    months = monthly_changes(store, accts)
    ts = total_series(store, accts)

    # headline tiles
    tiles = []
    up = sum(1 for _, c in months if c > 0)
    down = sum(1 for _, c in months if c < 0)
    if months and enough_history(st):
        streak = best_streak = 0
        for _, c in months:
            streak = streak + 1 if c > 0 else 0
            best_streak = max(best_streak, streak)
        cur = 0
        for _, c in reversed(months):
            if c > 0:
                cur += 1
            else:
                break
        tiles.append(("Up months", f"{up} of {len(months)}", f"{down} down · {len(months) - up - down} flat", ""))
        tiles.append(("Up streak", f"{cur} month{'s' if cur != 1 else ''}", f"longest {best_streak}", "gold" if cur and cur == best_streak else ""))
        avg_all = sum(c for _, c in months) / len(months)
        tiles.append(("Average month", signed(avg_all), f"over all {len(months)} months tracked", tone(avg_all)))
    # drawdown on the total series (like-for-like is not needed: it is about the total's own path)
    peak, peak_d, max_dd, max_dd_d = None, None, 0.0, None
    for d, v in ts:
        if peak is None or v > peak:
            peak, peak_d = v, d
        dd = (v - peak) / peak * 100 if peak else 0.0
        if dd < max_dd:
            max_dd, max_dd_d = dd, d
    tiles.append(("Biggest dip", f"{max_dd:.1f}%" if max_dd < 0 else "none yet",
                  f"from a high, on {nice_date(max_dd_d)}" if max_dd_d else "never below a previous high", "neg" if max_dd < 0 else ""))
    first_d = dt.date.fromisoformat(ts[0][0])
    years = (today - first_d).days / 365.25
    tiles.append(("Tracking", f"{(today - first_d).days} days", f"since {nice_date(ts[0][0])}", ""))
    # like-for-like: only the accounts that already had a balance on the first day, so an account
    # added later doesn't count as growth
    base = change_since(store, accts, ts[0][0])
    if years >= 1 and base and base[1] > 0 and base[0] + base[1] > 0:
        cagr = (((base[1] + base[0]) / base[1]) ** (1 / years) - 1) * 100
        tiles.append(("Growth per year", f"{cagr:+.1f}%", "compound, includes contributions", tone(cagr)))
    stat_html = "".join(f'<div class="stat {c}"><span class="stat-l">{esc(l)}</span><span class="stat-v">{esc(v)}</span>'
                        f'<span class="stat-s">{esc(sub)}</span></div>' for l, v, sub, c in tiles)

    # per-account breakdown
    slots = color_slots(store)
    def ch_cell(aid: int, on: str) -> str:
        c = change_since(store, [store.account(aid)], on)
        if not c:
            return '<td class="num muted">—</td>'
        pct = f'<div class="muted">{c[0] / c[1] * 100:+.1f}%</div>' if c[1] else ""
        return f'<td class="num {tone(c[0])}-t">{signed(c[0])}{pct}</td>'
    d30 = (today - dt.timedelta(days=30)).isoformat()
    d90 = (today - dt.timedelta(days=91)).isoformat()
    dytd = dt.date(today.year - 1, 12, 31).isoformat()
    d365 = (today - dt.timedelta(days=365)).isoformat()
    acc_rows = []
    for a in accts:
        c, d, _ = latest(store, a["id"])
        share = f"{c / total * 100:.0f}%" if c is not None and total else "—"
        acc_rows.append(f"""<tr><td><span class="sw s{slots[a['id']]}" aria-hidden="true"></span><a href="/account/{a['id']}">{esc(account_label(a))}</a>
<div class="muted">{esc(OWNER_LABELS[a['owner']])} · {nice_date(d)}</div></td>
<td class="num">{fmt_cents(c)}<div class="muted">{share + " of total" if c is not None and total else ""}</div></td>
{ch_cell(a['id'], d30)}{ch_cell(a['id'], d90)}{ch_cell(a['id'], dytd)}{ch_cell(a['id'], d365)}</tr>""")
    acc_table = f"""<section class="card"><h2>By account</h2><p class="fine swipe">Swipe the table sideways for 30 days, 3 months, YTD and 1 year.</p><div class="scroll"><table class="accts wide-t">
<thead><tr><th>Account</th><th class="num">Balance</th><th class="num">30 days</th><th class="num">3 months</th><th class="num">YTD</th><th class="num">1 year</th></tr></thead>
<tbody>{''.join(acc_rows)}</tbody></table></div></section>"""

    # split bars (owner for combined, source always)
    def split(title: str, parts: list[tuple[str, int, str]]) -> str:
        tot = sum(v for _, v, _ in parts) or 1
        segs = "".join(f'<span class="split-seg {cls} w{max(0, min(100, round(v / tot * 100)))}"></span>' for _, v, cls in parts if v)
        keys = "".join(f'<span class="split-key"><span class="sw {cls}-k"></span>{esc(lab)} <b>{fmt_cents(v)}</b> '
                       f'<span class="muted">{v / tot * 100:.0f}%</span></span>' for lab, v, cls in parts)
        return f'<div class="split"><div class="split-t">{esc(title)}</div><div class="split-bar">{segs}</div><div class="split-keys">{keys}</div></div>'
    splits = []
    if view == "combined":
        splits.append(split("Whose money", [(OWNER_LABELS[o], latest_total(store, [a for a in accts if a["owner"] == o]) or 0,
                                              f"own-{OWNERS.index(o) % 8 + 1}") for o in OWNERS]))
    splits.append(split("Where balances come from", [
        ("SimpleFIN (daily)", latest_total(store, [a for a in accts if a["source"] == "simplefin"]) or 0, "src-sf"),
        ("Statements", latest_total(store, [a for a in accts if a["source"] == "upload"]) or 0, "src-up")]))
    split_html = f'<section class="card">{"".join(splits)}</section>'

    # monthly bars + quarter/year tables
    bars = (f'<section class="card"><h2>Change by month</h2>{bar_chart(months[-24:], cls="desk")}'
            f'{bar_chart(months[-12:], W=360, H=200, cls="phone")}') + \
           f'<p class="fine">Last {min(24, len(months))} months (12 on a phone). Statement accounts move in the month their statement is dated.</p></section>'
    def ptable(title: str, step: str, fmt_label) -> str:
        rows = period_totals(store, accts, step)
        trs = []
        for lab, tot, ch in reversed(rows[-12:]):
            if tot is None:
                continue
            cc = (f'<td class="num {tone(ch[0])}-t">{signed(ch[0])}' + (f'<div class="muted">{ch[0] / ch[1] * 100:+.1f}%</div>' if ch[1] else "") + '</td>') \
                if ch else '<td class="num muted">—</td>'
            trs.append(f"<tr><td>{fmt_label(lab)}</td><td class=\"num\">{fmt_cents(tot)}</td>{cc}</tr>")
        return (f'<section class="card half"><h2>{title}</h2><table class="accts"><thead><tr><th>Period</th><th class="num">Total at end</th>'
                f'<th class="num">Change</th></tr></thead><tbody>{"".join(trs)}</tbody></table></section>')
    qlab = lambda ym: f"Q{(int(ym[5:]) - 1) // 3 + 1} {ym[:4]}" + (" (so far)" if ym == today.strftime("%Y-%m") and today.month % 3 else "")
    ylab = lambda y: y + (" (so far)" if y == str(today.year) else "")
    tables = f'<div class="halves">{ptable("By quarter", "quarter", qlab)}{ptable("By year", "year", ylab)}</div>'

    # straight-line outlook
    out_html = ""
    pace = st.get("avg_month")
    if pace and enough_history(st):
        rows = []
        for yrs in (1, 5, 10, 20):
            rows.append(f"<tr><td>In {yrs} year{'s' if yrs > 1 else ''} ({today.year + yrs})</td><td class=\"num\">{fmt_cents(int(total + pace * 12 * yrs))}</td></tr>")
        ms = []
        for m in MILESTONES:
            if m > total and pace > 0:
                months_needed = (m - total) / pace
                if months_needed <= 600:
                    eta = today + dt.timedelta(days=int(months_needed * 30.44))
                    ms.append(f"<tr><td>{fmt_cents(m).replace('.00', '')}</td><td class=\"num\">{eta.strftime('%b %Y')}</td></tr>")
            if len(ms) >= 5:
                break
        out_html = f"""<div class="halves"><section class="card half"><h2>If the pace holds</h2>
<table class="accts"><tbody>{''.join(rows)}</tbody></table></section>
<section class="card half"><h2>Milestones</h2><table class="accts"><tbody>{''.join(ms) or '<tr><td class="muted">Pace is flat or negative.</td></tr>'}</tbody></table></section></div>
<p class="fine">Straight line at {signed(pace)}/month (the last {st['n_months']} months' average). No growth rate, inflation or
change in contributions is assumed: it's a ruler, not a forecast.</p>"""

    body = (head + f'<section class="stats">{stat_html}</section>'
            + '<p class="fine">All changes include contributions (not investment returns) and only compare accounts that had a balance at both points.</p>'
            + bars + acc_table + split_html + tables + out_html)
    return page("Stats", body, user=user, csrf=csrf, nav="stats")


def delete_prompt(store: Store, acct) -> str:
    n = len(store.balances(acct["id"]))
    n_st = len(store.statements(acct["id"]))
    msg = (f"Delete “{account_label(acct)}” ({acct['institution']})? Its {n} balance{'s' if n != 1 else ''}"
           + (f" and {n_st} uploaded statement{'s' if n_st != 1 else ''}" if n_st else "") + " will be deleted.")
    if acct["source"] == "simplefin":
        msg += (" It won't come back on the next SimpleFIN sync "
                "(you can undo that on Connections).")
    return msg + " This can't be undone."


def render_accounts(store: Store, user, csrf: str, flash: str = "", flash_kind: str = "info") -> bytes:
    slots = color_slots(store)
    accts = store.accounts()
    rows, del_forms = [], []
    for i, a in enumerate(accts):
        c, d, _ = latest(store, a["id"])
        opts = "".join(f'<option value="{o}"{" selected" if o == a["owner"] else ""}>{esc(OWNER_LABELS[o])}</option>'
                       for o in [""] + list(OWNERS))
        rows.append(f"""<tr class="{'hidden' if a['hidden'] else ''}{' unowned' if not a['owner'] and not a['hidden'] else ''}">
<td><input type="hidden" name="id_{i}" value="{a['id']}">
<span class="sw s{slots[a['id']]}" aria-hidden="true"></span><input class="name-in" name="name_{i}" maxlength="120" value="{esc(a['display_name'])}" placeholder="{esc(a['name'])}" aria-label="Name for {esc(a['name'])}">
<div class="muted">{esc(a['institution'])} · {source_badge(a)} · <a href="/account/{a['id']}">open</a></div></td>
<td class="m-owner" data-l="Owner"><select name="owner_{i}" aria-label="Owner">{opts}</select></td>
<td class="ctr m-hide" data-l="Hide"><input type="checkbox" name="hidden_{i}" value="1"{' checked' if a['hidden'] else ''} aria-label="Hide"></td>
<td class="num m-bal">{fmt_cents(c)}<div class="muted">{nice_date(d)}</div></td>
<td class="act m-del"><button class="link danger" form="del-{a['id']}" aria-label="Delete {esc(account_label(a))}">Delete</button></td></tr>""")
        del_forms.append(f'<form id="del-{a["id"]}" method="post" action="/account/{a["id"]}/delete" '
                         f'data-confirm="{esc(delete_prompt(store, a))}">{csrf_field(csrf)}</form>')
    unowned = sum(1 for a in accts if not a["owner"] and not a["hidden"])
    if rows:
        table = f"""<form method="post" action="/accounts/bulk">{csrf_field(csrf)}<input type="hidden" name="n" value="{len(accts)}">
<p class="muted">Rename, pick owners and hide non-retirement accounts here, then save once. Names you type stick through every sync;
leave a name empty to use the institution's own name.{f' <b>{unowned} account(s) still need an owner or Hide.</b>' if unowned else ''}</p>
<div class="scroll"><table class="accts manage"><thead><tr><th>Account</th><th>Owner</th><th class="ctr">Hide</th><th class="num">Latest</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<p class="sticky-save"><button class="btn">Save changes</button></p></form>{''.join(del_forms)}"""
    else:
        table = '<p class="empty">No accounts yet.</p>'
    form = f"""<section class="card"><h2>Add a statement-upload account</h2>
<p class="muted">For accounts SimpleFIN can't reach. You'll upload a statement each time it arrives.
Linked accounts appear here by themselves after the next sync.</p>
<form method="post" action="/accounts/new" class="grid">{csrf_field(csrf)}
<label>Institution<input name="institution" required maxlength="120" placeholder="Plan provider"></label>
<label>Account name<input name="name" required maxlength="120" placeholder="Company 401(k)"></label>
<label>Owner{owner_select('owner', '')}</label>
<div><button class="btn">Add account</button></div></form></section>"""
    return page("Accounts", f'<h1>Accounts</h1><section class="card">{table}</section>{form}', user=user, csrf=csrf,
                nav="accounts", flash=flash, flash_kind=flash_kind)


def render_account(store: Store, acct, user, csrf: str, flash: str = "", flash_kind: str = "info") -> bytes:
    aid = acct["id"]
    bals = store.balances(aid)
    hist = []
    for b in bals[:400]:
        src = {"simplefin": "SimpleFIN", "statement": "Statement", "manual": "Typed in"}.get(b["source"], b["source"])
        file_link = (f' · <a href="/statement/{b["statement_id"]}/file" target="_blank" rel="noopener">{esc(b["statement_filename"])}</a>'
                     if b["statement_id"] else "")
        delete = ""
        if b["source"] != "simplefin":
            delete = (f'<form method="post" action="/balance/{b["id"]}/delete" class="inline" data-confirm="Delete this balance entry?">'
                      f'{csrf_field(csrf)}<button class="link danger">Delete</button></form>')
        note = f'<div class="muted">{esc(b["note"])}</div>' if b["note"] else ""
        hist.append(f'<tr><td>{nice_date(b["as_of"])}</td><td class="num">{fmt_cents(b["cents"])}</td>'
                    f'<td>{src}{file_link}{note}</td><td class="act">{delete}</td></tr>')
    hist_html = (f'<table class="accts"><thead><tr><th>Date</th><th class="num">Balance</th><th>Source</th><th></th></tr></thead>'
                 f'<tbody>{"".join(hist)}</tbody></table>') if hist else '<p class="empty">No balances yet.</p>'

    stmts = store.statements(aid)
    st_rows = "".join(
        f'<li><a href="/statement/{s["id"]}/file" target="_blank" rel="noopener">{esc(s["filename"])}</a> '
        f'<span class="muted">uploaded {nice_date(s["uploaded_at"])}'
        f'{(" · " + str(s["n_balances"]) + " balances, latest " + nice_date(s["balance_date"])) if s["n_balances"] > 1 else (" · balance " + fmt_cents(s["balance_cents"]) + " on " + nice_date(s["balance_date"])) if s["balance_date"] else " · <a href=/account/" + str(aid) + "/review?s=" + str(s["id"]) + ">needs a balance</a>"}'
        f'</span></li>' for s in stmts)

    is_upload = acct["source"] == "upload"
    up_title = "Upload statements" if is_upload else "Add past statements"
    up_help = ("PDF, CSV, TXT, PNG or JPG. Pick one file or many at once (24 MB per upload)."
               if is_upload else
               "SimpleFIN only sends today's balance. To fill in earlier history, pick your past quarterly statement "
               "PDFs (several at once is fine), or a CSV with Date and Balance columns.")
    upload = f"""<section class="card" id="upload"><h2>{up_title}</h2>
<p class="muted">{up_help} The page reads each ending balance and date, then shows them all for you to check before anything is saved.</p>
<form method="post" action="/account/{aid}/upload" enctype="multipart/form-data" class="grid">{csrf_field(csrf)}
<label class="wide">Statement files<input type="file" name="file" required multiple accept=".pdf,.csv,.txt,.png,.jpg,.jpeg"></label>
<div><button class="btn">Upload and read them</button></div></form></section>"""

    manual = f"""<details class="card"><summary><h2>Enter a balance without a statement</h2></summary>
<form method="post" action="/account/{aid}/balance" class="grid">{csrf_field(csrf)}
<label>Date<input type="date" name="as_of" required max="{dt.date.today().isoformat()}" value="{dt.date.today().isoformat()}"></label>
<label>Balance<input name="amount" required inputmode="decimal" placeholder="123,456.78"></label>
<label class="wide">Note (optional)<input name="note" maxlength="500"></label>
<div><button class="btn">Save balance</button></div></form></details>"""

    merge_html = ""
    targets = [t for t in store.accounts() if t["source"] == "upload" and t["id"] != aid]
    if acct["source"] == "simplefin" and targets:
        opts = "".join(f'<option value="{t["id"]}">{esc(t["institution"])} · {esc(account_label(t))} '
                       f'({esc(OWNER_LABELS[t["owner"]])})</option>' for t in targets)
        merge_html = f"""<form method="post" action="/account/{aid}/merge" class="grid merge" data-confirm="Merge into that account? Its statement history is kept and this link takes over its daily balance.">{csrf_field(csrf)}
<label class="wide">Same account as one you've been uploading statements for?<select name="into">{opts}</select></label>
<div><button class="btn ghost">Merge into it</button></div></form>
<p class="muted small">Merging keeps the statement account's history, owner and name, and from then on its balance comes from the link.</p>"""
    settings = f"""<details class="card"{' open' if not acct['owner'] else ''}><summary><h2>Account settings</h2></summary>
<form method="post" action="/account/{aid}/settings" class="grid">{csrf_field(csrf)}
<label>Owner{owner_select('owner', acct['owner'])}</label>
<label>Name on this page<input name="display_name" maxlength="120" value="{esc(acct['display_name'])}" placeholder="{esc(acct['name'])}"></label>
<label>Institution<input name="institution" maxlength="120" value="{esc(acct['institution'])}"></label>
<label class="check"><input type="checkbox" name="hidden" value="1"{' checked' if acct['hidden'] else ''}> Hide this account (not a retirement account)</label>
<div><button class="btn">Save</button></div></form>
{'<p class="muted">Balances for this account come from ' + 'SimpleFIN' + ' once a day. You can still type one in if a sync is stuck.</p>' if not is_upload else ''}
{merge_html}
<form method="post" action="/account/{aid}/delete" class="delete-acct" data-confirm="{esc(delete_prompt(store, acct))}">{csrf_field(csrf)}
<button class="btn ghost danger">Delete this account</button></form></details>"""

    head = f"""<h1>{esc(account_label(acct))}</h1>
<p class="muted">{esc(acct['institution'])} · {source_badge(acct)} · Owner: <b>{esc(OWNER_LABELS[acct['owner']])}</b></p>
<section class="card chart-card"><div id="chart" class="chart" data-account="{aid}" role="img" aria-label="Balance history; listed in the table below"></div></section>"""
    blocks = upload + manual
    stmts_html = f'<section class="card"><h2>Statements</h2><ul class="files">{st_rows}</ul></section>' if stmts else ""
    body = head + settings + blocks + stmts_html + f'<section class="card"><h2>History</h2>{hist_html}</section>'
    return page(account_label(acct), body, user=user, csrf=csrf, nav="accounts", flash=flash, flash_kind=flash_kind)


def render_confirm(store: Store, st, acct, g: statement.Guess | None, user, csrf: str, flash: str = "") -> bytes:
    found = ""
    if g:
        bits = []
        if g.balance_line:
            bits.append(f'Balance from: <code>{esc(g.balance_line)}</code>')
        if g.date_line:
            bits.append(f'Date from: <code>{esc(g.date_line)}</code>')
        found = ("<p class='muted'>" + "<br>".join(bits) + "</p>") if bits else \
            "<p class='muted'>Couldn't read a balance from this file; type it from the statement.</p>"
    amount = f"{g.cents / 100:.2f}" if g and g.cents is not None else ""
    as_of = g.as_of if g and g.as_of else ""
    body = f"""<h1>Confirm statement balance</h1>
<section class="card"><p><b>{esc(account_label(acct))}</b> · {esc(acct['institution'])}<br>
<a href="/statement/{st['id']}/file" target="_blank" rel="noopener">Open {esc(st['filename'])}</a> to check.</p>{found}
<form method="post" action="/statement/{st['id']}/confirm" class="grid">{csrf_field(csrf)}
<label>Statement date (period end)<input type="date" name="as_of" required max="{dt.date.today().isoformat()}" value="{esc(as_of)}"></label>
<label>Ending balance<input name="amount" required inputmode="decimal" value="{esc(amount)}" placeholder="123,456.78"></label>
<label class="wide">Note (optional)<input name="note" maxlength="500"></label>
<div><button class="btn">Save balance</button> <a href="/account/{acct['id']}" class="link">Later</a></div></form></section>"""
    return page("Confirm statement", body, user=user, csrf=csrf, nav="accounts", flash=flash)


def review_rows(store: Store, cfg: Config, acct, sids: list[int]) -> tuple[list[dict], list[str]]:
    """One row per balance found: a statement gives one, a history CSV gives many."""
    rows, notes = [], []
    saved = {(b["statement_id"], b["as_of"]) for b in store.balances(acct["id"]) if b["statement_id"]}
    for sid in sids[:MAX_FILES]:
        st = store.statement(sid)
        if not st or st["account_id"] != acct["id"]:
            continue
        fpath = os.path.join(cfg.statements_dir, st["stored_name"])
        ext = os.path.splitext(st["stored_name"])[1]
        text = statement.extract_text(fpath, ext) if os.path.exists(fpath) else ""
        if ext == ".csv":
            hist, msg = statement.parse_history_csv(text)
            if hist:
                for d, c in hist:
                    rows.append({"sid": sid, "file": st["filename"], "as_of": d, "cents": c, "src": "CSV row",
                                 "saved": (sid, d) in saved})
                continue
            notes.append(f"{st['filename']}: {msg}")
            continue
        g = statement.guess(text)
        rows.append({"sid": sid, "file": st["filename"], "as_of": g.as_of or "", "cents": g.cents,
                     "src": g.balance_line or "Couldn't read a balance: type it from the file",
                     "saved": bool(g.as_of) and (sid, g.as_of) in saved})
    rows.sort(key=lambda r: r["as_of"] or "9999")
    return rows, notes


def render_review(store: Store, cfg: Config, acct, sids: list[int], user, csrf: str, flash: str = "",
                  flash_kind: str = "info") -> bytes:
    rows, notes = review_rows(store, cfg, acct, sids)
    today = dt.date.today().isoformat()
    trs = []
    for i, r in enumerate(rows):
        ok = bool(r["as_of"]) and r["cents"] is not None and not r["saved"]
        amount = f"{r['cents'] / 100:.2f}" if r["cents"] is not None else ""
        status = ' <span class="badge">already saved</span>' if r["saved"] else ""
        trs.append(f"""<div class="rv">
<div class="rv-head"><a href="/statement/{r['sid']}/file" target="_blank" rel="noopener">{esc(r['file'])}</a>{status}
<div class="muted">{esc(r['src'])}</div></div>
<input type="hidden" name="sid_{i}" value="{r['sid']}">
<div class="rv-fields">
<label>Date (period end)<input type="date" name="as_of_{i}" value="{esc(r['as_of'])}" max="{today}"></label>
<label>Ending balance<input name="amount_{i}" value="{esc(amount)}" inputmode="decimal" placeholder="0.00"></label>
<label class="check rv-save"><input type="checkbox" name="inc_{i}" value="1"{' checked' if ok else ''}> Save</label>
</div></div>""")
    note_html = "".join(f'<div class="flash warn">{esc(n)}</div>' for n in notes)
    if not rows:
        body = f'<h1>Check balances</h1>{note_html}<p><a href="/account/{acct["id"]}#upload">Back to the account</a></p>'
        return page("Check balances", body, user=user, csrf=csrf, nav="accounts", flash=flash, flash_kind=flash_kind)
    body = f"""<h1>Check balances</h1>
<p class="muted"><b>{esc(account_label(acct))}</b> · {esc(acct['institution'])}. Each row is one ending balance read from
your files. Open a file to compare, fix anything that's wrong, untick what you don't want, then save. Nothing is saved until you do.</p>
{note_html}
<form method="post" action="/account/{acct['id']}/review" class="card">{csrf_field(csrf)}
<input type="hidden" name="n" value="{len(rows)}">
<div class="rv-list">{''.join(trs)}</div>
<p><button class="btn">Save ticked balances</button> <a href="/account/{acct['id']}" class="link">Cancel</a></p></form>"""
    return page("Check balances", body, user=user, csrf=csrf, nav="accounts", flash=flash, flash_kind=flash_kind)


def render_settings(store: Store, cfg: Config, user, csrf: str, flash: str = "", flash_kind: str = "info") -> bytes:
    access = simplefin.load_access_url(cfg.access_path)
    runs = store.sync_runs(10)
    if access:
        status = (f'<p>Connected to <b>{esc(simplefin.access_host(access))}</b> with a read-only access token. '
                  f'Balances sync {esc(cfg.sync_time)}. No bank or brokerage password is stored here.</p>'
                  
                  f'<form method="post" action="/settings/disconnect" class="inline" data-confirm="Forget the SimpleFIN access token on this server? Also revoke it in SimpleFIN Bridge.">'
                  f'{csrf_field(csrf)}<button class="btn ghost danger">Disconnect</button></form>')
    else:
        status = '<p>Not connected yet.</p>'
    connect = f"""<section class="card"><h2>{'Replace the' if access else 'Connect'} SimpleFIN token</h2>
<ol class="steps"><li>Sign in at <b>SimpleFIN Bridge</b> (bridge.simplefin.org) and link your retirement accounts there.
Anything Bridge can't reach stays on statement uploads.</li><li>In Bridge, create a <b>setup token</b> for a new app and copy it.</li>
<li>Paste it below. The page trades it for a read-only access token once; the setup token is then used up.</li></ol>
<form method="post" action="/settings/connect" class="grid" autocomplete="off">{csrf_field(csrf)}
<label class="wide">Setup token<textarea name="token" rows="3" required spellcheck="false" autocomplete="off"></textarea></label>
<div><button class="btn">Connect</button></div></form>
<p class="muted small">SimpleFIN Bridge is a paid service (about $1.50/month or $15/year at the time of writing); signing up is up to you.</p></section>"""
    run_rows = "".join(
        f'<tr><td>{esc(r["started_at"].replace("T", " ")[:16])} UTC</td><td>{esc(r["trigger"])}</td>'
        f'<td>{"✓" if r["ok"] else "✗"}</td><td>{esc(r["message"])}</td></tr>' for r in runs)
    log = (f'<section class="card"><h2>Recent syncs</h2><table class="accts"><thead><tr><th>Started</th><th>By</th>'
           f'<th>OK</th><th>Result</th></tr></thead><tbody>{run_rows}</tbody></table></section>') if runs else ""
    sync_btn = (f'<form method="post" action="/settings/sync" class="inline">{csrf_field(csrf)}'
                f'<button class="btn">Sync everything now</button></form>')
    body = (f'<h1>Connections</h1><p class="muted">Daily balances come from SimpleFIN Bridge. '
            f'Accounts neither can reach use statement uploads.</p><p>{sync_btn}</p>'
            f'<h2 class="sec">SimpleFIN</h2><section class="card">{status}</section>{connect}'
            f'{render_ignored(store, csrf)}{log}')
    return page("Connections", body, user=user, csrf=csrf, nav="settings", flash=flash, flash_kind=flash_kind)


def render_ignored(store: Store, csrf: str) -> str:
    rows = store.ignored()
    if not rows:
        return ""
    items = "".join(
        f'<li>{esc(r["label"])} <span class="muted">(deleted '
        f'{nice_date(r["deleted_at"])})</span> <form method="post" action="/settings/unignore" class="inline">{csrf_field(csrf)}'
        f'<input type="hidden" name="kind" value="{esc(r["kind"])}"><input type="hidden" name="ext" value="{esc(r["ext_id"])}">'
        f'<button class="link">Let it come back</button></form></li>' for r in rows)
    return (f'<details class="card"><summary><h2>Deleted linked accounts ({len(rows)})</h2></summary>'
            f'<p class="muted">Syncs skip these. "Let it come back" re-adds it on the next sync, starting from that day '
            f'(its old history was deleted).</p><ul class="files">{items}</ul></details>')


# -- HTTP -----------------------------------------------------------------
class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        os.makedirs(cfg.statements_dir, mode=0o700, exist_ok=True)
        os.chmod(cfg.data_dir, 0o700)
        self.store = Store(cfg.db_path)
        self.store.clamp_future_dates(dt.date.today().isoformat())
        self.signer = auth.Signer(cfg.session_secret if len(cfg.session_secret) >= 32 else secrets.token_hex(32))
        self.oidc = (auth.OIDC(cfg.oidc_issuer, cfg.oidc_client_id, cfg.oidc_client_secret,
                               cfg.public_url + "/auth/callback", cfg.allowed_groups) if cfg.oidc_ready else None)


class Handler(BaseHTTPRequestHandler):
    server_version = "retirement/1.0"
    app: App

    # plumbing ------------------------------------------------------------
    def log_message(self, fmt, *args):  # no query strings in logs
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _cookies(self) -> dict[str, str]:
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            return {}
        return {k: v.value for k, v in c.items()}

    def _set_cookie(self, name: str, value: str, max_age: int) -> str:
        secure = "; Secure" if self.app.cfg.public_url.startswith("https://") else ""
        return f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

    def _send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8",
              headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        if not any(h[0] == "Content-Security-Policy" for h in headers or []):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self'; frame-ancestors 'none'; "
                             "form-action 'self'; base-uri 'none'")
        for k, v in headers or []:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, to: str, cookies: list[str] | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()

    def _flash_redirect(self, to: str, msg: str, kind: str = "info") -> None:
        sep = "&" if "?" in to else "?"
        frag = ""
        if "#" in to:
            to, frag = to.split("#", 1)
            frag = "#" + frag
        self._redirect(f"{to}{sep}{urllib.parse.urlencode({'m': msg, 'k': kind})}{frag}")

    def _user(self) -> auth.User | None:
        if self.app.cfg.auth_disabled:
            return auth.User("local", "Local test", "local")
        return auth.user_from_cookie(self.app.signer, self._cookies().get(auth.SESSION_COOKIE))

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("Upload is too large (24 MB per upload; send fewer files at a time).")
        return self.rfile.read(n) if n else b""

    def _form(self) -> tuple[dict[str, str], dict[str, list[tuple[str, bytes]]]]:
        ctype = self.headers.get("Content-Type", "")
        raw = self._body()
        if ctype.startswith("multipart/form-data"):
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b"Content-Type: " + ctype.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
            fields, files = {}, {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if not name:
                    continue
                payload = part.get_payload(decode=True) or b""
                fname = part.get_filename()
                if fname is not None:
                    files.setdefault(name, []).append((os.path.basename(fname.replace("\\", "/")), payload))
                else:
                    fields[name] = payload.decode("utf-8", errors="replace")
            return fields, files
        q = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        return {k: v[-1] for k, v in q.items()}, {}

    def _csrf_ok(self, user: auth.User, fields: dict[str, str]) -> bool:
        origin = self.headers.get("Origin")
        if origin and origin.rstrip("/") != self.app.cfg.public_url and not self.app.cfg.auth_disabled:
            return False
        return secrets.compare_digest(fields.get("csrf", ""), self.app.signer.csrf(user.sid))

    def _flash(self, query: dict) -> tuple[str, str]:
        kind = query.get("k", ["info"])[-1]
        return query.get("m", [""])[-1][:300], kind if kind in ("info", "ok", "warn", "err") else "info"

    # dispatch ------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._get()
        except Exception:
            traceback.print_exc()
            self._send(500, b"Internal error", "text/plain; charset=utf-8")

    def do_POST(self):
        try:
            self._post()
        except ValueError as exc:
            self._send(400, str(exc).encode(), "text/plain; charset=utf-8")
        except Exception:
            traceback.print_exc()
            self._send(500, b"Internal error", "text/plain; charset=utf-8")

    def _require_user(self) -> auth.User | None:
        user = self._user()
        if user:
            return user
        if not self.app.oidc:
            self._send(503, page("Sign-in not set up", '<h1>Sign-in isn’t set up yet</h1><p>This page only opens '
                                 'through your sign-in provider (OIDC). Set OIDC_* and SESSION_SECRET in <code>.env</code>.</p>',
                                 user=None, csrf=""))
            return None
        self._redirect("/auth/login?" + urllib.parse.urlencode({"next": self.path}))
        return None

    def _get(self):
        u = urllib.parse.urlsplit(self.path)
        path, query = u.path, urllib.parse.parse_qs(u.query)
        app = self.app

        if path == "/healthz":
            return self._send(200, b"ok", "text/plain; charset=utf-8")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/auth/login":
            if not app.oidc:
                return self._send(503, b"Sign-in is not configured.", "text/plain; charset=utf-8")
            nxt = query.get("next", ["/"])[-1]
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/"
            url, cookie = app.oidc.start(app.signer, nxt)
            return self._redirect(url, [self._set_cookie(auth.LOGIN_COOKIE, cookie, auth.LOGIN_TTL)])
        if path == "/auth/callback":
            if not app.oidc:
                return self._send(503, b"Sign-in is not configured.", "text/plain; charset=utf-8")
            try:
                user, nxt = app.oidc.finish(app.signer, self._cookies().get(auth.LOGIN_COOKIE),
                                            {k: v[-1] for k, v in query.items()})
            except auth.AuthError as exc:
                return self._send(403, page("Sign-in failed", f'<h1>Sign-in failed</h1><p>{esc(exc)}</p>'
                                            f'<p><a class="btn" href="/auth/login">Try again</a></p>', user=None, csrf=""))
            return self._redirect(nxt, [self._set_cookie(auth.SESSION_COOKIE, auth.session_cookie(app.signer, user),
                                                         auth.SESSION_TTL),
                                        self._set_cookie(auth.LOGIN_COOKIE, "", 0)])

        user = self._require_user()
        if not user:
            return
        csrf = app.signer.csrf(user.sid)
        flash, kind = self._flash(query)
        parts = [p for p in path.split("/") if p]

        if path == "/":
            return self._redirect("/view/combined")
        if len(parts) == 2 and parts[0] == "view" and parts[1] in VIEWS:
            return self._send(200, render_dashboard(app.store, app.cfg, parts[1], user, csrf, flash))
        if path == "/calc":
            view = query.get("view", ["combined"])[-1]
            return self._send(200, render_calc_page(app.store, view if view in VIEWS else "combined", user, csrf))
        if path == "/stats":
            view = query.get("view", ["combined"])[-1]
            return self._send(200, render_stats_page(app.store, view if view in VIEWS else "combined", user, csrf))
        if path == "/accounts":
            return self._send(200, render_accounts(app.store, user, csrf, flash, kind))
        if path == "/settings":
            return self._send(200, render_settings(app.store, app.cfg, user, csrf, flash, kind))
        if path == "/api/series":
            view = query.get("view", ["combined"])[-1]
            if "account" in query:
                acct = app.store.account(_int(query["account"][-1]))
                if not acct:
                    return self._send(404, b"{}", "application/json")
                slots = color_slots(app.store)
                pts = app.store.daily_series([acct["id"]])[acct["id"]]
                data = {"dates": [d for d, _ in pts], "accounts": [{
                    "id": acct["id"], "label": account_label(acct), "institution": acct["institution"],
                    "owner": OWNER_LABELS[acct["owner"]], "slot": slots[acct["id"]], "values": [c for _, c in pts]}]}
            elif view in VIEWS:
                data = series_payload(app.store, view)
            else:
                return self._send(404, b"{}", "application/json")
            return self._send(200, json.dumps(data).encode(), "application/json")
        if len(parts) == 3 and parts[0] == "account" and parts[2] == "review":
            acct = app.store.account(_int(parts[1]))
            if not acct:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            sids = [_int(x) for x in query.get("s", [""])[-1].split(",") if x.strip()]
            return self._send(200, render_review(app.store, app.cfg, acct, sids, user, csrf, flash, kind))
        if len(parts) == 2 and parts[0] == "account":
            acct = app.store.account(_int(parts[1]))
            if not acct:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            return self._send(200, render_account(app.store, acct, user, csrf, flash, kind))
        if len(parts) == 3 and parts[0] == "statement":
            st = app.store.statement(_int(parts[1]))
            if not st:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            if parts[2] == "file":
                return self._statement_file(st)
            if parts[2] == "confirm":
                acct = app.store.account(st["account_id"])
                fpath = os.path.join(app.cfg.statements_dir, st["stored_name"])
                ext = os.path.splitext(st["stored_name"])[1]
                g = statement.guess(statement.extract_text(fpath, ext)) if os.path.exists(fpath) else None
                return self._send(200, render_confirm(app.store, st, acct, g, user, csrf, flash))
        return self._send(404, b"Not found", "text/plain; charset=utf-8")

    def _post(self):
        path = urllib.parse.urlsplit(self.path).path
        app = self.app
        if path == "/auth/logout":
            out = [self._set_cookie(auth.SESSION_COOKIE, "", 0)]
            end = app.oidc.logout_url() if app.oidc else None
            return self._redirect(end or "/", out)
        user = self._user()
        if not user:
            return self._send(401, b"Sign in first.", "text/plain; charset=utf-8")
        fields, files = self._form()
        if not self._csrf_ok(user, fields):
            return self._send(403, b"The form expired; go back, reload and try again.", "text/plain; charset=utf-8")
        parts = [p for p in path.split("/") if p]
        s = app.store

        if path == "/accounts/new":
            inst, name, owner = fields.get("institution", "").strip(), fields.get("name", "").strip(), fields.get("owner", "")
            if not inst or not name or owner not in OWNERS:
                return self._flash_redirect("/accounts", "Institution, name and owner are all needed.", "err")
            aid = s.add_upload_account(inst, name, owner)
            return self._flash_redirect(f"/account/{aid}#upload", "Account added. Upload its latest statement.", "ok")

        if path == "/accounts/bulk":
            changed = 0
            for i in range(min(max(_int(fields.get("n")), 0), 2000)):
                acct = s.account(_int(fields.get(f"id_{i}")))
                if not acct:
                    continue
                owner = fields.get(f"owner_{i}", acct["owner"])
                owner = owner if owner in OWNERS else ""
                name = fields.get(f"name_{i}", acct["display_name"]).strip()[:120]
                hidden = fields.get(f"hidden_{i}") == "1"
                if (owner, name, int(hidden)) != (acct["owner"], acct["display_name"], acct["hidden"]):
                    s.update_account(acct["id"], owner=owner, display_name=name, hidden=hidden)
                    changed += 1
            return self._flash_redirect("/accounts", f"Saved changes to {changed} account{'s' if changed != 1 else ''}.", "ok")
        if path == "/settings/unignore":
            s.unignore(fields.get("kind", ""), fields.get("ext", ""))
            return self._flash_redirect("/settings", "It will come back on the next sync.", "ok")
        if path == "/settings/connect":
            try:
                access = simplefin.claim(fields.get("token", ""))
            except simplefin.SimpleFINError as exc:
                return self._flash_redirect("/settings", str(exc), "err")
            simplefin.save_access_url(app.cfg.access_path, access)
            ok, msg = run_sync(s, app.cfg, f"connect:{user.username}", only="simplefin")
            return self._flash_redirect("/settings", ("Connected. " if ok else "Connected, but the first sync failed: ") + msg,
                                        "ok" if ok else "warn")
        if path == "/settings/sync":
            last = s.last_sync_started()
            if last and time.time() - dt.datetime.fromisoformat(last).timestamp() < MANUAL_SYNC_MIN_GAP:
                return self._flash_redirect("/settings", "Synced less than an hour ago; SimpleFIN limits how often "
                                            "it can be asked. Try later.", "warn")
            ok, msg = run_sync(s, app.cfg, f"button:{user.username}")
            return self._flash_redirect("/settings", msg, "ok" if ok else "err")
        if path == "/settings/disconnect":
            try:
                os.remove(app.cfg.access_path)
            except FileNotFoundError:
                pass
            return self._flash_redirect("/settings", "Access token removed from this server. Revoke the app in "
                                        "SimpleFIN Bridge too. Balance history is kept.", "ok")

        if len(parts) == 3 and parts[0] == "account":
            acct = s.account(_int(parts[1]))
            if not acct:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            aid = acct["id"]
            back = f"/account/{aid}"
            if parts[2] == "delete":
                label = account_label(acct)
                for fname in s.delete_account(aid, user.username):
                    try:
                        os.remove(os.path.join(app.cfg.statements_dir, os.path.basename(fname)))
                    except FileNotFoundError:
                        pass
                return self._flash_redirect("/accounts", f"Deleted “{label}”.", "ok")
            if parts[2] == "merge":
                into = s.account(_int(fields.get("into")))
                if not into:
                    return self._flash_redirect(back, "Pick the account to merge into.", "err")
                try:
                    s.merge_into(aid, into["id"])
                except ValueError as exc:
                    return self._flash_redirect(back, f"Not merged: {exc}", "err")
                return self._flash_redirect(f"/account/{into['id']}", "Merged. History is kept; daily balances now come "
                                            "from the link.", "ok")
            if parts[2] == "settings":
                owner = fields.get("owner", "")
                if owner not in OWNERS:
                    return self._flash_redirect(back, "Pick an owner.", "err")
                s.update_account(aid, owner=owner, display_name=fields.get("display_name", ""),
                                 institution=fields.get("institution", acct["institution"]),
                                 hidden=fields.get("hidden") == "1")
                return self._flash_redirect(back, "Saved.", "ok")
            if parts[2] == "balance":
                try:
                    as_of, cents = parse_date(fields.get("as_of", "")), parse_amount(fields.get("amount", ""))
                except ValueError as exc:
                    return self._flash_redirect(back, f"Not saved: {exc}", "err")
                s.set_balance(aid, as_of, cents, "manual", note=fields.get("note", ""), entered_by=user.username)
                return self._flash_redirect(back, f"Saved {fmt_cents(cents)} for {nice_date(as_of)}.", "ok")
            if parts[2] == "upload":
                picked = [f for f in files.get("file", []) if f[0] or f[1]]
                if not picked:
                    return self._flash_redirect(back + "#upload", "Pick at least one file.", "err")
                if len(picked) > MAX_FILES:
                    return self._flash_redirect(back + "#upload", f"Up to {MAX_FILES} files per upload.", "err")
                sids, problems = [], []
                for fname, data in picked:
                    try:
                        ext, ctype = statement.check_upload(fname, data)
                    except statement.UploadError as exc:
                        problems.append(f"{fname or 'file'}: {exc}")
                        continue
                    digest = hashlib.sha256(data).hexdigest()
                    dup = s.statement_by_hash(aid, digest)
                    if dup:
                        sids.append(dup["id"])
                        continue
                    stored = secrets.token_hex(16) + ext
                    fpath = os.path.join(app.cfg.statements_dir, stored)
                    fd = os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    sids.append(s.add_statement(aid, fname or f"statement{ext}", stored, ctype, len(data), digest,
                                                user.username))
                if not sids:
                    return self._flash_redirect(back + "#upload", " ".join(problems)[:300], "err")
                to = f"/account/{aid}/review?s=" + ",".join(str(x) for x in dict.fromkeys(sids))
                if problems:
                    return self._flash_redirect(to, "Skipped: " + " ".join(problems)[:280], "warn")
                return self._redirect(to)
            if parts[2] == "review":
                saved, bad = 0, []
                for i in range(min(max(_int(fields.get("n")), 0), 5000)):
                    if fields.get(f"inc_{i}") != "1":
                        continue
                    st = s.statement(_int(fields.get(f"sid_{i}")))
                    if not st or st["account_id"] != aid:
                        continue
                    try:
                        as_of = parse_date(fields.get(f"as_of_{i}", ""))
                        cents = parse_amount(fields.get(f"amount_{i}", ""))
                    except ValueError as exc:
                        bad.append(f"row {i + 1}: {exc}")
                        continue
                    s.set_balance(aid, as_of, cents, "statement", statement_id=st["id"],
                                  note="imported from " + st["filename"], entered_by=user.username)
                    saved += 1
                msg = f"Saved {saved} balance{'s' if saved != 1 else ''}."
                if bad:
                    msg += " Not saved: " + "; ".join(bad)[:250]
                return self._flash_redirect(back, msg, "warn" if bad else "ok")

        if len(parts) == 3 and parts[0] == "statement" and parts[2] == "confirm":
            st = s.statement(_int(parts[1]))
            if not st:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            try:
                as_of, cents = parse_date(fields.get("as_of", "")), parse_amount(fields.get("amount", ""))
            except ValueError as exc:
                return self._flash_redirect(f"/statement/{st['id']}/confirm", f"Not saved: {exc}", "err")
            s.set_balance(st["account_id"], as_of, cents, "statement", statement_id=st["id"],
                          note=fields.get("note", ""), entered_by=user.username)
            return self._flash_redirect(f"/account/{st['account_id']}",
                                        f"Saved {fmt_cents(cents)} for {nice_date(as_of)}.", "ok")

        if len(parts) == 3 and parts[0] == "balance" and parts[2] == "delete":
            bid = _int(parts[1])
            row = s._q("SELECT account_id FROM balances WHERE id = ?", (bid,))
            if not row:
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            s.delete_balance(bid)
            return self._flash_redirect(f"/account/{row[0]['account_id']}", "Balance entry deleted. The statement file is kept.", "ok")

        return self._send(404, b"Not found", "text/plain; charset=utf-8")

    def _static(self, rel: str):
        full = os.path.realpath(os.path.join(PUBLIC_DIR, rel))
        if not full.startswith(os.path.realpath(PUBLIC_DIR) + os.sep) or not os.path.isfile(full):
            return self._send(404, b"Not found", "text/plain; charset=utf-8")
        with open(full, "rb") as fh:
            data = fh.read()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype)

    def _statement_file(self, st):
        fpath = os.path.join(self.app.cfg.statements_dir, st["stored_name"])
        if not os.path.isfile(fpath):
            return self._send(404, b"File missing", "text/plain; charset=utf-8")
        with open(fpath, "rb") as fh:
            data = fh.read()
        disp = "inline" if st["content_type"] in ("application/pdf", "image/png", "image/jpeg") else "attachment"
        fname = urllib.parse.quote(st["filename"])
        self._send(200, data, st["content_type"], [
            ("Content-Disposition", f"{disp}; filename*=UTF-8''{fname}"),
            ("Content-Security-Policy", "sandbox; default-src 'none'; img-src 'self'; object-src 'self'"),
        ])


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def main() -> None:
    cfg = Config()
    os.makedirs(cfg.data_dir, mode=0o700, exist_ok=True)
    if len(sys.argv) > 1 and sys.argv[1] == "sync":
        store = Store(cfg.db_path)
        ok, msg = run_sync(store, cfg, "timer")
        print(("OK: " if ok else "FAILED: ") + msg)
        sys.exit(0 if ok else 1)
    if not cfg.oidc_ready and not cfg.auth_disabled:
        print("WARNING: OIDC_* / SESSION_SECRET not set: every page answers 503 until they are.", file=sys.stderr)
    Handler.app = App(cfg)
    srv = ThreadingHTTPServer((cfg.bind, cfg.port), Handler)
    print(f"retirement listening on {cfg.bind}:{cfg.port} (public URL {cfg.public_url})", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
