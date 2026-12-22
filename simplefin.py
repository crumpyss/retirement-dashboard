"""Minimal SimpleFIN client (https://www.simplefin.org/protocol.html), standard library only.

Flow:
  1. The person creates a *setup token* at SimpleFIN Bridge and pastes it into the page.
  2. claim(setup_token) base64-decodes it to a one-time claim URL and POSTs to it; the reply
     is the *access URL* (https://user:pass@host/path). That URL is read-only: it can list
     balances and transactions, never move money. It is stored on the CT only (mode 600).
  3. fetch_accounts(access_url) GETs <access>/accounts?balances-only=1 once a day.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

USER_AGENT = "retirement-dashboard/1.0"
TIMEOUT = 60


class SimpleFINError(Exception):
    """Message is safe to show: it never contains the access URL or its credentials."""


@dataclass
class Account:
    sf_id: str
    institution: str
    name: str
    currency: str
    balance_cents: int
    balance_date: str  # ISO date


@dataclass
class FetchResult:
    accounts: list[Account] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)  # bridge-reported problems (e.g. a connection needs re-auth)


def _ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def decode_setup_token(token: str) -> str:
    t = "".join((token or "").split())
    if not t:
        raise SimpleFINError("Paste the setup token first.")
    try:
        url = base64.b64decode(t + "=" * (-len(t) % 4), validate=False).decode("utf-8").strip()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token (not base64).") from exc
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise SimpleFINError("The setup token doesn't decode to an https claim URL.")
    return url


def claim(setup_token: str) -> str:
    """Exchange a setup token for an access URL. A token can be claimed exactly once."""
    claim_url = decode_setup_token(setup_token)
    req = urllib.request.Request(claim_url, data=b"", method="POST",
                                 headers={"User-Agent": USER_AGENT, "Content-Length": "0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ctx()) as resp:
            body = resp.read(4096).decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise SimpleFINError("SimpleFIN refused the token (403): it was already claimed or has expired. "
                                 "Make a new setup token at SimpleFIN Bridge.") from None
        raise SimpleFINError(f"Claim failed: HTTP {exc.code} from {urllib.parse.urlsplit(claim_url).hostname}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SimpleFINError(f"Couldn't reach SimpleFIN to claim the token: {getattr(exc, 'reason', exc)}") from None
    p = urllib.parse.urlsplit(body)
    if p.scheme != "https" or not p.username or not p.password or not p.hostname:
        raise SimpleFINError("SimpleFIN's reply wasn't a valid access URL.")
    return body


def _split_access(access_url: str) -> tuple[str, str]:
    p = urllib.parse.urlsplit(access_url)
    if p.scheme != "https" or not p.hostname or p.username is None:
        raise SimpleFINError("Stored access URL is invalid; reconnect SimpleFIN.")
    host = p.hostname + (f":{p.port}" if p.port else "")
    base = urllib.parse.urlunsplit(("https", host, p.path.rstrip("/"), "", ""))
    creds = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
    return base, "Basic " + base64.b64encode(creds.encode()).decode()


def _epoch_to_date(v) -> str:
    """Balance date in local time (set the server's time zone to yours), never after today.
    In UTC an evening sync lands on tomorrow's date and the balance drops out of today's total."""
    today = dt.date.today()
    try:
        d = dt.datetime.fromtimestamp(int(v)).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return today.isoformat()
    return min(d, today).isoformat()


def parse_accounts_payload(data: dict) -> FetchResult:
    from store import parse_amount  # local import keeps this module usable on its own

    res = FetchResult()
    # Protocol v1: "errors" is a list of strings. Bridge's newer form: "errlist" of objects.
    for e in data.get("errors") or []:
        res.messages.append(str(e)[:300])
    for e in data.get("errlist") or []:
        if isinstance(e, dict):
            res.messages.append(str(e.get("msg") or e.get("message") or e.get("code") or e)[:300])
    conns = {c.get("conn_id") or c.get("id"): c for c in (data.get("connections") or []) if isinstance(c, dict)}
    for a in data.get("accounts") or []:
        if not isinstance(a, dict) or not a.get("id"):
            continue
        org = a.get("org") or {}
        inst = org.get("name") or org.get("domain") or ""
        if not inst and a.get("conn_id") in conns:
            inst = conns[a["conn_id"]].get("name") or conns[a["conn_id"]].get("org_name") or ""
        try:
            cents = parse_amount(str(a.get("balance", "")))
        except ValueError:
            res.messages.append(f"Skipped {a.get('name') or a['id']}: unreadable balance.")
            continue
        res.accounts.append(Account(
            sf_id=str(a["id"])[:200],
            institution=str(inst)[:120],
            name=str(a.get("name") or "Account")[:120],
            currency=str(a.get("currency") or "USD")[:8],
            balance_cents=cents,
            balance_date=_epoch_to_date(a.get("balance-date")),
        ))
    return res


def fetch_accounts(access_url: str) -> FetchResult:
    base, auth = _split_access(access_url)
    start = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).timestamp())
    url = f"{base}/accounts?" + urllib.parse.urlencode({"balances-only": "1", "start-date": start})
    req = urllib.request.Request(url, headers={"Authorization": auth, "User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ctx()) as resp:
            raw = resp.read(10 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise SimpleFINError("SimpleFIN says access was revoked (403). Make a new setup token and reconnect.") from None
        if exc.code == 402:
            raise SimpleFINError("SimpleFIN says payment is required (402): check the Bridge subscription.") from None
        raise SimpleFINError(f"SimpleFIN returned HTTP {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SimpleFINError(f"Couldn't reach SimpleFIN: {getattr(exc, 'reason', exc)}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise SimpleFINError("SimpleFIN returned something that isn't JSON.") from None
    if not isinstance(data, dict):
        raise SimpleFINError("Unexpected SimpleFIN response.")
    return parse_accounts_payload(data)


# -- access URL file ------------------------------------------------------
def save_access_url(path: str, access_url: str) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(access_url.strip() + "\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def load_access_url(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            v = fh.read().strip()
        return v or None
    except FileNotFoundError:
        return None


def access_host(access_url: str | None) -> str:
    if not access_url:
        return ""
    return urllib.parse.urlsplit(access_url).hostname or ""
