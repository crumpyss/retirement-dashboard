"""Statement uploads: file checks and a best-effort guess of the ending balance and date.

The guess only pre-fills the confirm form; a person always checks it before it's saved.
PDF text comes from `pdftotext` (poppler-utils), run without a shell and with a timeout.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
from dataclasses import dataclass

MAX_BYTES = 20 * 1024 * 1024

# extension -> (content type, magic prefixes or None for text)
ALLOWED = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".csv": ("text/csv", None),
    ".txt": ("text/plain", None),
}


class UploadError(ValueError):
    pass


def check_upload(filename: str, data: bytes) -> tuple[str, str]:
    """Returns (extension, content_type) or raises UploadError."""
    if not data:
        raise UploadError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise UploadError("The file is over 20 MB.")
    name = (filename or "").lower()
    ext = next((e for e in ALLOWED if name.endswith(e)), None)
    if not ext:
        raise UploadError("Upload a PDF, CSV, TXT, PNG or JPG statement.")
    ctype, magics = ALLOWED[ext]
    if magics is None:
        try:
            data[:65536].decode("utf-8")
        except UnicodeDecodeError:
            try:
                data[:65536].decode("latin-1")
            except UnicodeDecodeError:
                raise UploadError("That text file isn't readable text.") from None
        if b"\x00" in data[:65536]:
            raise UploadError("That text file contains binary data.")
    elif not any(data.startswith(m) for m in magics):
        raise UploadError(f"The file's contents don't match its {ext} name.")
    return ext, ctype


def extract_text(path: str, ext: str) -> str:
    if ext in (".csv", ".txt"):
        with open(path, "rb") as fh:
            return fh.read(MAX_BYTES).decode("utf-8", errors="replace")
    if ext == ".pdf" and shutil.which("pdftotext"):
        try:
            out = subprocess.run(["pdftotext", "-layout", "-l", "20", path, "-"],
                                 capture_output=True, timeout=30, check=False)
            return out.stdout.decode("utf-8", errors="replace")
        except (subprocess.TimeoutExpired, OSError):
            return ""
    return ""  # images: no OCR, the person types the numbers


@dataclass
class Guess:
    cents: int | None = None
    as_of: str | None = None
    balance_line: str = ""
    date_line: str = ""


AMOUNT = r"\(?-?\$?\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})\)?|\(?-?\$?\s?\d+\.\d{2}\)?"
AMOUNT_RE = re.compile(AMOUNT)

# Most specific first. The first keyword that appears wins.
BALANCE_KEYS = [
    "ending account balance", "ending balance", "closing balance", "ending value",
    "total account balance", "account balance as of", "account balance on",
    "total vested balance", "vested balance", "total balance", "account value", "balance as of",
]

MONTHS = "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
DATE_RES = [
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b"), "mdy"),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
    (re.compile(rf"\b({MONTHS})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I), "Mdy"),
]
DATE_HINTS = ("period ending", "statement period", "ending", "through", "as of", " to ", " - ", "–", "period")


def _mk_date(kind: str, m: re.Match) -> dt.date | None:
    try:
        if kind == "mdy":
            mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            y += 2000 if y < 100 else 0
        elif kind == "ymd":
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            mo = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(m.group(1)[:3].lower()) + 1
            d, y = int(m.group(2)), int(m.group(3))
        return dt.date(y, mo, d)
    except (ValueError, IndexError):
        return None


def _dates_in(line: str) -> list[tuple[int, dt.date]]:
    found = []
    for rx, kind in DATE_RES:
        for m in rx.finditer(line):
            d = _mk_date(kind, m)
            if d and dt.date(1990, 1, 1) <= d <= dt.date.today() + dt.timedelta(days=1):
                found.append((m.start(), d))
    return sorted(found)


def guess(text: str) -> Guess:
    from store import parse_amount

    g = Guess()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    low = [ln.lower() for ln in lines]

    for key in BALANCE_KEYS:
        for i, ln in enumerate(low):
            if key not in ln:
                continue
            tail = lines[i][ln.index(key) + len(key):]
            amts = [a for a in AMOUNT_RE.findall(tail) if "." in a]
            if not amts and i + 1 < len(lines):
                amts = [a for a in AMOUNT_RE.findall(lines[i + 1]) if "." in a]
            if amts:
                try:
                    g.cents = parse_amount(amts[-1])
                    g.balance_line = lines[i][:200]
                except ValueError:
                    continue
                break
        if g.cents is not None:
            break

    # Date: a line with a period hint -> its last date (end of the period). Else the latest date anywhere.
    best: dt.date | None = None
    for i, ln in enumerate(low):
        if any(h in ln for h in DATE_HINTS):
            ds = _dates_in(lines[i])
            if ds:
                best, g.date_line = ds[-1][1], lines[i][:200]
                break
    if best is None:
        all_dates = [d for ln in lines for _, d in _dates_in(ln)]
        if all_dates:
            best = max(all_dates)
    if best:
        g.as_of = best.isoformat()
    return g


# -- CSV balance history ---------------------------------------------------
DATE_HEADS = ("statement date", "period end", "as of", "as-of", "date", "period")
BALANCE_HEADS = ("ending balance", "closing balance", "account balance", "total balance", "vested balance",
                 "market value", "balance", "total value", "value", "total")
TXN_HINTS = ("transaction", "activity", "shares", "action", "description", "investment", "fund")


def _parse_any_date(cell: str) -> str | None:
    found = _dates_in(cell.strip())
    return found[-1][1].isoformat() if found else None


def parse_history_csv(text: str, limit: int = 2000) -> tuple[list[tuple[str, int]], str]:
    """Rows of (ISO date, cents) from a balance-history CSV, plus a message when nothing could be used.
    Accepts a header with a date column and a balance column in any order (extra columns ignored),
    or a bare two-column date,balance file. A transaction history (no balance column) is refused:
    summing transactions without share prices would give wrong balances."""
    import csv
    import io
    from store import parse_amount

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [], "The CSV is empty."
    try:
        dialect = csv.Sniffer().sniff("\n".join(lines[:20]), delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO("\n".join(lines)), dialect))
    di = bi = None
    start, width = 0, 0
    for r_i, row in enumerate(rows[:15]):  # header may sit under a few title lines
        low = [c.strip().lower() for c in row]
        d = next((i for h in DATE_HEADS for i, c in enumerate(low) if c == h or c.startswith(h)), None)
        if d is None:
            d = next((i for i, c in enumerate(low) if "date" in c), None)
        b = next((i for h in BALANCE_HEADS for i, c in enumerate(low) if c == h or c.startswith(h)), None)
        if d is not None and b is not None and d != b:
            di, bi, start, width = d, b, r_i + 1, len(row)
            break
        if d is not None and any(any(t in c for t in TXN_HINTS) for c in low):
            return [], ("That CSV looks like a transaction history, not balances, so it can't be turned into "
                        "balances reliably. Upload the quarterly statement PDFs instead.")
    if di is None:  # no header: try plain "date,balance"
        di, bi, start = 0, 1, 0
    out: dict[str, int] = {}
    for row in rows[start:]:
        if len(row) <= max(di, bi):
            continue
        d = _parse_any_date(row[di])
        if not d:
            continue
        cell = row[bi]
        extra = len(row) - width if width else 0
        if extra > 0:  # an unquoted "$120,000.00" split into several cells: glue the pieces back
            pieces = row[bi:bi + extra + 1]
            if all(re.fullmatch(r"\d{3}(\.\d{2})?\)?", p.strip()) for p in pieces[1:]):
                cell = ",".join(pieces)
        try:
            out[d] = parse_amount(cell)
        except ValueError:
            continue
        if len(out) >= limit:
            break
    if not out:
        return [], "Couldn't find date and balance columns in that CSV (expected columns like Date and Balance)."
    return sorted(out.items()), ""
