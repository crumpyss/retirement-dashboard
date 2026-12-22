"""SQLite storage for the retirement accounts page.

Amounts are kept as integer cents so totals never pick up float error.
Dates are ISO strings (YYYY-MM-DD).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import threading
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable

# Owners are configured with OWNERS="you:You,partner:Partner" (slug:label, comma separated).
# Lists/dicts are mutated in place so modules that imported them see the configured values.
OWNERS: list[str] = []
OWNER_LABELS: dict[str, str] = {}


def configure_owners(spec: str) -> None:
    pairs = []
    for part in (spec or "").split(","):
        if not part.strip():
            continue
        slug, _, label = part.partition(":")
        slug = re.sub(r"[^a-z0-9_-]", "", slug.strip().lower())[:20]
        if slug and slug not in ("combined", "") and slug not in [p[0] for p in pairs]:
            pairs.append((slug, (label.strip() or slug.title())[:30]))
    if not pairs:
        pairs = [("you", "You"), ("partner", "Partner")]
    OWNERS[:] = [p[0] for p in pairs]
    OWNER_LABELS.clear()
    OWNER_LABELS.update(dict(pairs))
    OWNER_LABELS[""] = "Unassigned"


configure_owners(os.environ.get("OWNERS", ""))

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL CHECK (source IN ('simplefin', 'upload')),
    sf_id         TEXT UNIQUE,              -- SimpleFIN account id (NULL for upload accounts)
    institution   TEXT NOT NULL DEFAULT '',
    name          TEXT NOT NULL,            -- name as reported / entered
    display_name  TEXT NOT NULL DEFAULT '', -- optional nicer name
    owner         TEXT NOT NULL DEFAULT '',  -- '' or one of OWNERS (checked in code)
    currency      TEXT NOT NULL DEFAULT 'USD',
    hidden        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS statements (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    filename      TEXT NOT NULL,            -- original name, display only
    stored_name   TEXT NOT NULL UNIQUE,     -- name on disk (random)
    content_type  TEXT NOT NULL,
    size          INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    uploaded_at   TEXT NOT NULL,
    uploaded_by   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS balances (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of         TEXT NOT NULL,
    cents         INTEGER NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('simplefin', 'statement', 'manual')),
    statement_id  INTEGER REFERENCES statements(id) ON DELETE SET NULL,
    note          TEXT NOT NULL DEFAULT '',
    entered_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    UNIQUE (account_id, as_of, source)
);
CREATE INDEX IF NOT EXISTS balances_account_date ON balances(account_id, as_of);

-- Linked accounts the owner deleted: syncs skip them so they don't come back.
CREATE TABLE IF NOT EXISTS ignored_links (
    kind          TEXT NOT NULL,            -- 'simplefin'
    ext_id        TEXT NOT NULL,
    label         TEXT NOT NULL DEFAULT '',
    deleted_at    TEXT NOT NULL,
    deleted_by    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, ext_id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    ok            INTEGER NOT NULL DEFAULT 0,
    trigger       TEXT NOT NULL DEFAULT 'timer',
    accounts_seen INTEGER NOT NULL DEFAULT 0,
    message       TEXT NOT NULL DEFAULT ''
);
"""


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def parse_amount(text: str) -> int:
    """'$1,234.56' / '(12.00)' / '-12' -> cents. Raises ValueError."""
    s = (text or "").strip().replace(",", "").replace("$", "").replace(" ", "")
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if not s:
        raise ValueError("amount is empty")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {text!r}") from exc
    if not d.is_finite() or abs(d) >= Decimal("1e12"):
        raise ValueError(f"amount out of range: {text!r}")
    cents = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -cents if neg else cents


def parse_date(text: str) -> str:
    """Accept YYYY-MM-DD (HTML date input). Returns ISO date. Raises ValueError."""
    d = dt.date.fromisoformat((text or "").strip())
    if d > dt.date.today() + dt.timedelta(days=1):
        raise ValueError("date is in the future")
    if d.year < 1980:
        raise ValueError("date is too old")
    return d.isoformat()


def fmt_cents(cents: int | None) -> str:
    if cents is None:
        return "—"
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}${c // 100:,}.{c % 100:02d}"


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)

    # -- helpers -----------------------------------------------------------
    def _q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    def _x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._db.execute(sql, tuple(args))
            return cur.lastrowid or cur.rowcount

    # -- accounts ----------------------------------------------------------
    def add_upload_account(self, institution: str, name: str, owner: str) -> int:
        owner = owner if owner in OWNERS else ""
        return self._x(
            "INSERT INTO accounts (source, institution, name, owner, created_at) VALUES ('upload', ?, ?, ?, ?)",
            (institution.strip()[:120], name.strip()[:120], owner, now_iso()),
        )

    def upsert_simplefin_account(self, sf_id: str, institution: str, name: str, currency: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT id FROM accounts WHERE sf_id = ?", (sf_id,)).fetchone()
            if row:
                # display_name (the rename) is never touched; institution only fills in when empty
                self._db.execute(
                    "UPDATE accounts SET institution = CASE WHEN institution = '' THEN ? ELSE institution END, "
                    "name = ?, currency = ? WHERE id = ?",
                    (institution[:120], name[:120], currency[:8] or "USD", row["id"]),
                )
                return int(row["id"])
            cur = self._db.execute(
                "INSERT INTO accounts (source, sf_id, institution, name, currency, created_at) "
                "VALUES ('simplefin', ?, ?, ?, ?, ?)",
                (sf_id, institution[:120], name[:120], currency[:8] or "USD", now_iso()),
            )
            return int(cur.lastrowid)

    def delete_account(self, account_id: int, by: str = "") -> list[str]:
        """Delete an account with its balances and statement rows. A linked account is remembered in
        ignored_links so the next sync doesn't recreate it. Returns statement file names to remove."""
        with self._lock:
            a = self._db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not a:
                return []
            files = [r["stored_name"] for r in
                     self._db.execute("SELECT stored_name FROM statements WHERE account_id = ?", (account_id,))]
            label = f"{a['institution']} · {(a['display_name'] or a['name'])}"[:200]
            self._db.execute("BEGIN")
            try:
                for kind, ext in (("simplefin", a["sf_id"]),):
                    if ext:
                        self._db.execute("INSERT OR REPLACE INTO ignored_links (kind, ext_id, label, deleted_at, deleted_by) "
                                         "VALUES (?, ?, ?, ?, ?)", (kind, ext, label, now_iso(), by))
                self._db.execute("DELETE FROM balances WHERE account_id = ?", (account_id,))
                self._db.execute("DELETE FROM statements WHERE account_id = ?", (account_id,))
                self._db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return files

    def is_ignored(self, kind: str, ext_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM ignored_links WHERE kind = ? AND ext_id = ?", (kind, ext_id)))

    def ignored(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM ignored_links ORDER BY deleted_at DESC")

    def unignore(self, kind: str, ext_id: str) -> None:
        self._x("DELETE FROM ignored_links WHERE kind = ? AND ext_id = ?", (kind, ext_id))

    def merge_into(self, src_id: int, dst_id: int) -> None:
        """Fold a newly linked SimpleFIN account into an existing statement account so its
        history carries over: balances and statements move to dst, dst takes over the link, src goes."""
        with self._lock:
            src = self._db.execute("SELECT * FROM accounts WHERE id = ?", (src_id,)).fetchone()
            dst = self._db.execute("SELECT * FROM accounts WHERE id = ?", (dst_id,)).fetchone()
            if not src or not dst or src_id == dst_id:
                raise ValueError("pick two different accounts")
            if src["source"] != "simplefin" or dst["source"] != "upload":
                raise ValueError("only a linked account can be merged into a statement account")
            self._db.execute("BEGIN")
            try:
                self._db.execute("UPDATE OR IGNORE balances SET account_id = ? WHERE account_id = ?", (dst_id, src_id))
                self._db.execute("UPDATE statements SET account_id = ? WHERE account_id = ?", (dst_id, src_id))
                self._db.execute("UPDATE accounts SET sf_id = NULL WHERE id = ?", (src_id,))
                self._db.execute(
                    "UPDATE accounts SET source = ?, sf_id = ?, "
                    "owner = CASE WHEN owner = '' THEN ? ELSE owner END, hidden = 0 WHERE id = ?",
                    (src["source"], src["sf_id"], src["owner"], dst_id))
                self._db.execute("DELETE FROM accounts WHERE id = ?", (src_id,))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def update_account(self, account_id: int, *, owner: str | None = None, display_name: str | None = None,
                       institution: str | None = None, hidden: bool | None = None) -> None:
        sets, args = [], []
        if owner is not None:
            if owner not in OWNERS and owner != "":
                raise ValueError("unknown owner")
            sets.append("owner = ?"); args.append(owner)
        if display_name is not None:
            sets.append("display_name = ?"); args.append(display_name.strip()[:120])
        if institution is not None:
            sets.append("institution = ?"); args.append(institution.strip()[:120])
        if hidden is not None:
            sets.append("hidden = ?"); args.append(1 if hidden else 0)
        if sets:
            args.append(account_id)
            self._x(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", args)

    def account(self, account_id: int) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM accounts WHERE id = ?", (account_id,))
        return rows[0] if rows else None

    def accounts(self, include_hidden: bool = True) -> list[sqlite3.Row]:
        sql = "SELECT * FROM accounts"
        if not include_hidden:
            sql += " WHERE hidden = 0"
        return self._q(sql + " ORDER BY owner = '', owner, institution, COALESCE(NULLIF(display_name, ''), name)")

    # -- balances ----------------------------------------------------------
    def set_balance(self, account_id: int, as_of: str, cents: int, source: str, *,
                    statement_id: int | None = None, note: str = "", entered_by: str = "") -> int:
        return self._x(
            "INSERT INTO balances (account_id, as_of, cents, source, statement_id, note, entered_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (account_id, as_of, source) DO UPDATE SET cents = excluded.cents, "
            "statement_id = COALESCE(excluded.statement_id, balances.statement_id), "
            "note = excluded.note, entered_by = excluded.entered_by, created_at = excluded.created_at",
            (account_id, as_of, cents, source, statement_id, note.strip()[:500], entered_by, now_iso()),
        )

    def clamp_future_dates(self, today: str) -> int:
        """Move SimpleFIN balances dated after `today` (old UTC dates) back to today; an existing row wins."""
        with self._lock:
            n = self._db.execute("UPDATE OR IGNORE balances SET as_of = ? WHERE source = 'simplefin' AND as_of > ?",
                                 (today, today)).rowcount
            self._db.execute("DELETE FROM balances WHERE source = 'simplefin' AND as_of > ?", (today,))
            return n

    def delete_balance(self, balance_id: int) -> None:
        self._x("DELETE FROM balances WHERE id = ? AND source != 'simplefin'", (balance_id,))

    def balances(self, account_id: int) -> list[sqlite3.Row]:
        return self._q(
            "SELECT b.*, s.filename AS statement_filename FROM balances b "
            "LEFT JOIN statements s ON s.id = b.statement_id "
            "WHERE b.account_id = ? ORDER BY b.as_of DESC, b.id DESC",
            (account_id,),
        )

    def daily_series(self, account_ids: list[int]) -> dict[int, list[tuple[str, int]]]:
        """One value per account per date. If several sources report the same day,
        a statement/manual entry wins over SimpleFIN (the person typed it on purpose)."""
        if not account_ids:
            return {}
        marks = ",".join("?" * len(account_ids))
        rows = self._q(
            f"SELECT account_id, as_of, cents, source FROM balances WHERE account_id IN ({marks}) "
            "ORDER BY account_id, as_of, CASE WHEN source = 'simplefin' THEN 0 ELSE 1 END",
            account_ids,
        )
        out: dict[int, dict[str, int]] = {i: {} for i in account_ids}
        for r in rows:
            out[r["account_id"]][r["as_of"]] = r["cents"]  # later (preferred) source overwrites
        return {k: sorted(v.items()) for k, v in out.items()}

    # -- statements --------------------------------------------------------
    def add_statement(self, account_id: int, filename: str, stored_name: str, content_type: str,
                      size: int, sha256: str, uploaded_by: str) -> int:
        return self._x(
            "INSERT INTO statements (account_id, filename, stored_name, content_type, size, sha256, uploaded_at, uploaded_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, filename[:200], stored_name, content_type, size, sha256, now_iso(), uploaded_by),
        )

    def statement(self, statement_id: int) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM statements WHERE id = ?", (statement_id,))
        return rows[0] if rows else None

    def statement_by_hash(self, account_id: int, sha256: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM statements WHERE account_id = ? AND sha256 = ?", (account_id, sha256))
        return rows[0] if rows else None

    def statements(self, account_id: int) -> list[sqlite3.Row]:
        # A CSV can carry many balances: one row per file, with the latest balance and a count.
        return self._q(
            "SELECT s.*, MAX(b.as_of) AS balance_date, COUNT(b.id) AS n_balances, "
            "(SELECT b2.cents FROM balances b2 WHERE b2.statement_id = s.id ORDER BY b2.as_of DESC LIMIT 1) AS balance_cents "
            "FROM statements s LEFT JOIN balances b ON b.statement_id = s.id "
            "WHERE s.account_id = ? GROUP BY s.id ORDER BY s.uploaded_at DESC",
            (account_id,),
        )

    # -- sync runs ---------------------------------------------------------
    def start_sync(self, trigger: str) -> int:
        return self._x("INSERT INTO sync_runs (started_at, trigger) VALUES (?, ?)", (now_iso(), trigger))

    def finish_sync(self, run_id: int, ok: bool, accounts_seen: int, message: str) -> None:
        self._x(
            "UPDATE sync_runs SET finished_at = ?, ok = ?, accounts_seen = ?, message = ? WHERE id = ?",
            (now_iso(), 1 if ok else 0, accounts_seen, message[:2000], run_id),
        )

    def sync_runs(self, limit: int = 10) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,))

    def last_sync_started(self, trigger: str | None = None) -> str | None:
        sql, args = "SELECT started_at FROM sync_runs", []
        if trigger:
            sql += " WHERE trigger = ?"; args.append(trigger)
        rows = self._q(sql + " ORDER BY id DESC LIMIT 1", args)
        return rows[0]["started_at"] if rows else None


def account_label(acct: sqlite3.Row) -> str:
    return (acct["display_name"] or acct["name"]).strip()


def carry_forward(series: dict[int, list[tuple[str, int]]]) -> tuple[list[str], dict[int, list[int | None]]]:
    """Align per-account series onto the union of dates, carrying each account's last
    known balance forward (None before its first balance). Statement accounts only
    report monthly/quarterly, so without this the total would dip on every other date."""
    dates = sorted({d for pts in series.values() for d, _ in pts})
    aligned: dict[int, list[int | None]] = {}
    for acct_id, pts in series.items():
        vals: list[int | None] = []
        i, last = 0, None
        for d in dates:
            while i < len(pts) and pts[i][0] <= d:
                last = pts[i][1]
                i += 1
            vals.append(last)
        aligned[acct_id] = vals
    return dates, aligned
