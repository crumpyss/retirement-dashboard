# A self-hosted retirement dashboard: every account, one number, no passwords

![Dashboard with demo data](docs/dashboard.png)

*All screenshots use made-up demo data (`demo_seed.py`): fictional people, plans and balances.*

Most households I know have retirement money scattered across three to six places: a current 401(k), an old
employer's plan, a rollover IRA, a Roth or two. Every provider has its own login and its own "as of" date, and
none of them answers the question you actually have: **how much do we have, together, and is it growing?**

This is a small web app that answers that question. It runs on your own server, shows one view per person
plus a **Combined** view, and keeps the history so you can watch the total over time. It never stores a bank or
brokerage password.

## What it does

- **One total per person, and one for the household.** Each account has an owner. The top tabs switch between
  each person and Combined; the hero card shows the total with its 30-day and 1-year change.
- **Balances arrive two ways:**
  - **SimpleFIN Bridge**, once a day, for every account Bridge can reach. The app holds only a **read-only**
    access token: it can see balances, never move money.
  - **Statement uploads** for accounts Bridge can't reach (some 401(k) recordkeepers don't sync). Drop in the
    quarterly PDF; the app reads the ending balance and period-end date and asks you to confirm.
- **History import.** Pick a stack of old statement PDFs at once, or a CSV with date and balance columns. Every
  balance found lands on one review screen where you can fix, untick or save them. Nothing saves without that step.
- **Stats.** Year to date, monthly pace, all-time high, best and toughest month, and progress to the next round
  milestone on the main page; a separate **Stats** tab adds monthly change bars, a per-account table (30 days,
  3 months, YTD, 1 year), quarter and year tables, who-owns-what and where-it-comes-from splits, and a
  straight-line "if the pace holds" table.
- **Will we be able to retire?** A **Calculator** tab answers that at your *current* savings rate, in plain words,
  with a chance for every possible retirement age (details below).
- **Tidy accounts in one place.** Link everything in Bridge, then on the **Accounts** tab rename accounts, pick owners,
  hide the checking account you never meant to count, or delete it. Renames survive every sync, and a deleted linked
  account stays deleted (the next sync skips it; you can let it come back from Connections).
- **Phone first, dark mode included.** It's the page you check from the couch.

| Statement review | Stats tab | Phone, dark mode |
|---|---|---|
| ![Review screen](docs/statement-review.png) | ![Stats tab](docs/stats.png) | ![Phone](docs/phone-dark.png) |

## How it works

### SimpleFIN, the read-only bridge

[SimpleFIN](https://www.simplefin.org/protocol.html) is a tiny open protocol for reading financial data.
[SimpleFIN Bridge](https://bridge.simplefin.org) is a paid service (a small yearly fee; check their site for the
current price) that logs in to your institutions for you. Credentials live at Bridge, not in this app.

1. In Bridge you link your accounts and create a **setup token** for a new app.
2. You paste that token into the app's **SimpleFIN** page. The token is just a base64-encoded *claim URL*. The app
   POSTs to it once and gets back an **access URL** (`https://user:pass@host/simplefin`). The setup token is now
   used up.
3. Once a day a systemd timer runs `server.py sync`, which GETs `<access URL>/accounts?balances-only=1` and stores
   each account's balance for that day.

The access URL is stored in `data/simplefin-access` (mode 600) and never logged or shown. To revoke it, delete the
app in Bridge; the app's **Disconnect** button also forgets it locally. Bridge limits how often you may ask, so the
"Sync now" button only works once an hour.

New accounts from Bridge show up in a **needs an owner** banner and count in no total until you pick a person, or
hide them (a checking account you linked for another app, say).

### Statements, for everything else

An upload is stored as-is (random file name, mode 600) and, for PDFs, run through `pdftotext -layout`. A small set of
rules then looks for the ending balance (`Ending Balance`, `Closing Balance`, `Vested Balance`, ...) and the period
end (`Statement Period: 07/01/2026 to 09/30/2026`, `as of September 30, 2026`, ...). Those guesses only pre-fill the
review form: a person always confirms. Images are accepted too, but there is no OCR; you type the numbers.

Why not import transaction history? Because a 401(k) transaction export lists contributions and share
movements, not balances. Rebuilding a balance needs every fund's daily price, which the file doesn't have, so the
app refuses those files and says so.

### Getting the arithmetic right

A dashboard like this is mostly bookkeeping, and three details matter more than they look:

- **Carry forward.** A statement account reports once a quarter, a SimpleFIN account every day. Every total uses
  each account's *latest* balance, so the quarterly account doesn't vanish between statements. The chart draws
  steps, not slopes, for the same reason: a balance holds until the next one.
- **Like-for-like changes.** When you add an account, its first balance is not "growth". Every change (30 days,
  1 year, YTD, monthly) only compares accounts that had a balance at *both* points, and says so when it leaves one out.
- **Honest labels.** "Change" includes your own contributions, so it is not an investment return, and the page
  says that. Monthly pace, month rankings and milestone dates stay hidden until there are at least three months and
  three dated balances; projections are a straight line, labelled as a ruler, not a forecast.

Dates are stored in the server's local time zone. SimpleFIN reports UTC timestamps, and an evening sync would
otherwise be dated tomorrow and drop out of today's total, which is how I found out.

### Stack

Python 3 **standard library only** (`http.server`, `sqlite3`, `urllib`), SQLite for storage, `pdftotext` from
poppler-utils for PDFs, and about 200 lines of vanilla JavaScript for the chart. No framework, no npm, no CDN: the
page loads nothing from outside your network. Amounts are stored as integer cents.

## The calculator: "can we retire at our current savings rate?"

![Calculator with demo data](docs/calculator.png)

It starts from the real total on the page (per person or combined) and asks for the rest: ages, how much you save now,
what you'll spend, Social Security. The answer comes first, as a sentence: **"Yes: you can retire at 65"**,
**"Probably, with some risk"**, or **"Not yet at 65 on your current savings"**, followed by a ladder showing the chance
of the money lasting for every retirement age from 50 to 75.

- **Your current savings rate, three ways:** percent of pay (salary, your %, your employer's %), dollars per month, or
  **from your history**: once the page has about six months of balances, it takes the average monthly growth, removes
  the market growth you'd expect, and treats the rest as what you're saving. If markets fell and the estimate goes
  negative, it says so instead of pretending.
- **Today's dollars throughout.** Returns are converted to real returns (minus inflation), so every number reads in
  today's money, and Social Security and spending rise with inflation automatically.
- **A chance, not a single line.** 1,000 simulated markets with random yearly returns around your averages give the
  chance the money lasts, plus a good-to-bad range on the chart. The simulation is seeded, so results don't jitter
  while you type, and it all runs in the browser.
- **What would fix it.** If you're short, it works out the three levers that each get you to a 90% chance: the monthly
  savings needed (and what that is as a percent of pay), the retirement age, or the spending level.

It's a planning sketch: no taxes, fees, required withdrawals or sequence-of-returns modelling beyond the random draws,
and the page says so.

## Managing accounts

![Accounts tab with demo data](docs/accounts.png)

Linking a whole brokerage login brings in every account behind it, including ones that aren't retirement money. The
Accounts tab is one table: type a name, pick an owner, tick Hide, save once. Names are stored separately from what the
institution reports, so syncs never overwrite them. **Delete** removes an account with its history and statements
after a confirm that names it; for a SimpleFIN account it also records the account id so the next sync skips it.
A linked account can also be **merged** into a statement account you were already tracking, so its history carries over.

## Security and privacy

- **No bank or brokerage passwords**, anywhere. SimpleFIN access is read-only.
- **Sign-in is required.** The app is an OIDC client (authorization code + PKCE) for any provider (Authentik,
  Keycloak, Authelia, ...). Optionally restrict it to groups from the ID token's `groups` claim. Without OIDC
  settings every page answers 503; the `AUTH_DISABLED=1` switch for local testing is ignored unless the server listens
  on loopback.
- Sessions are HMAC-signed cookies (`HttpOnly`, `Secure`, `SameSite=Lax`); every form carries a CSRF token.
- Strict Content-Security-Policy (`'self'` only, no inline scripts), `no-store` caching, uploaded files served with
  `Content-Security-Policy: sandbox`.
- Keep it **off the public internet**. Put it behind your reverse proxy with a LAN-only (or VPN-only) access rule.

## Setup

Tested on Debian 13 with Python 3.13; any recent Linux with Python 3.11+ should do.

```bash
# 1. Packages and a service user
apt install python3 poppler-utils ca-certificates
useradd --system --home /opt/retirement --shell /usr/sbin/nologin retirement

# 2. Code and data
git clone <this repo> /opt/retirement
mkdir -p /opt/retirement/data && chown retirement: /opt/retirement/data && chmod 700 /opt/retirement/data

# 3. Settings
cp /opt/retirement/env.example /opt/retirement/.env
chown retirement: /opt/retirement/.env && chmod 600 /opt/retirement/.env
$EDITOR /opt/retirement/.env          # OWNERS, PUBLIC_URL, OIDC_*, SESSION_SECRET

# 4. Time zone (balance dates follow it)
timedatectl set-timezone America/Chicago   # yours

# 5. Services
cp /opt/retirement/deploy/*.service /opt/retirement/deploy/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now retirement.service retirement-sync.timer
```

Then:

1. **Sign-in provider:** create an OAuth2/OIDC app (confidential client) with redirect URI
   `https://<your host>/auth/callback` and scopes `openid profile email`. Put its issuer URL, client ID and secret in
   `.env`. In Authentik the issuer looks like `https://auth.example.lan/application/o/<slug>/`.
2. **Reverse proxy:** point your host name at `http://<server>:8090`, force HTTPS, allow request bodies of at least
   25 MB (statement uploads), and restrict access to your LAN or VPN.
3. **SimpleFIN:** sign up at Bridge, link your accounts, create a setup token, paste it on the **SimpleFIN** page.
4. **Statement accounts:** on **Accounts**, add each account Bridge can't reach and upload its latest statement.
5. **History:** on any account page, use **Add past statements** with as many old statements as you have.

### Configuration

| Setting | Meaning |
|---|---|
| `OWNERS` | People, as `slug:Label` pairs: `alex:Alex,sam:Sam`. Each gets a tab; Combined adds them up. |
| `PUBLIC_URL` | The https URL people use. Also the OIDC redirect base and the allowed `Origin` for forms. |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Your provider's OIDC client. |
| `ALLOWED_GROUPS` | Optional comma-separated groups allowed in (from the `groups` claim). |
| `SESSION_SECRET` | 48+ random characters for cookie signing. |
| `BIND`, `PORT`, `DATA_DIR` | Listen address, port (8090), data folder. |
| `SYNC_TIME_LABEL` | Text shown on the SimpleFIN page; match `deploy/retirement-sync.timer`. |

## Try it with demo data

```bash
DATA_DIR=/tmp/rt-demo OWNERS="alex:Alex,sam:Sam" python3 demo_seed.py
DATA_DIR=/tmp/rt-demo OWNERS="alex:Alex,sam:Sam" AUTH_DISABLED=1 python3 server.py
# open http://127.0.0.1:8090
```

Tests: `python3 -m unittest -v test_retirement.py`.

## Limitations

- Bridge sends today's balance only, so history before you connect comes from statements.
- The calculator is deliberately simple (see above); use it to compare choices, not as a precise forecast.
- The statement reader is a set of text rules, tuned on typical US 401(k)/IRA statements. Unusual layouts fall
  back to typing the numbers; scanned (image-only) PDFs have no text to read.
- One currency is assumed (USD formatting).
- No investment-return math (time-weighted or money-weighted): that needs cash flows, which balances alone don't give.

## License

MIT. See [LICENSE](LICENSE).
