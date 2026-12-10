#!/usr/bin/env python3
"""
Email-finding waterfall with quota tracking and Reoon verification.

    pip install requests python-dotenv
    cp .env.example .env            # fill in your keys
    python lead_pipeline.py run leads.csv     # columns: first_name,last_name,domain
    python lead_pipeline.py quota             # show usage per provider

Flow per lead:
    for each provider (PROVIDER_ORDER, default leadocean -> apollo -> prospeo -> hunter),
    skipping ones without a key, out of credits, or paused by the API:
        find email -> verify (Reoon, or trust LeadOcean "verified") -> stop on "valid"
    keep the best "risky" result (catch-all / role account) as a fallback.

.env keys:
    LEADOCEAN_API_KEY, APOLLO_API_KEY, PROSPEO_API_KEY, HUNTER_API_KEY, REOON_API_KEY
    <NAME>_LIMIT        credits per period (LeadOcean free = 1000 lifetime; paid = set high)
    <NAME>_RESET_DAY    day of month the counter resets (1-28)
    PROVIDER_ORDER      e.g. "leadocean,apollo,prospeo,hunter"
    LEADOCEAN_REVERIFY  "1" = Reoon-check LeadOcean "verified" emails too (default: trust them)
"""
import argparse
import csv
import os
import sqlite3
import sys
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

DB_PATH = os.getenv("DB_PATH", "leads.db")
TIMEOUT = 30
PLACEHOLDER_EMAILS = ("email_not_unlocked",)


class QuotaExhausted(Exception):
    """Raised by a provider when the API says we're out of credits / paced.

    until: datetime (UTC) when the provider can be tried again, or None = until the
    monthly counter resets. reason: human readable text for logs and alerts.
    """

    def __init__(self, provider, until=None, reason=""):
        super().__init__(provider)
        self.provider = provider
        self.until = until
        self.reason = reason


# Set by app.py: called as ON_EXHAUSTED(provider, until, reason) when a provider runs dry.
ON_EXHAUSTED = None


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# Providers that know their real per-call cost add it here (records/credits spent by
# the current call, this thread). None = unknown -> the waterfall counts 1 per match.
COST = threading.local()


def _add_cost(n):
    COST.n = (getattr(COST, "n", None) or 0) + n


# ---------------------------------------------------------------- LeadOcean
LEADOCEAN_BASE = "https://api.leadocean.io"
# Work-email statuses from LeadOcean. "verified" = their own SMTP check accepted it.
LEADOCEAN_VALID = {"verified"}


def _norm(text):
    text = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def leadocean_request(method, path, *, params=None, json_body=None, _retry=True):
    """One LeadOcean call. Returns parsed JSON (dict) or None on 404 / no match.

    402 (free allowance spent) and 429 with X-Quota-State (fair-use pace) raise
    QuotaExhausted so the waterfall moves on to Apollo & co. A plain 429 rate limit
    or a 503 is retried once.
    """
    r = requests.request(
        method,
        LEADOCEAN_BASE + path,
        headers={"x-api-key": os.environ["LEADOCEAN_API_KEY"], "content-type": "application/json"},
        params=params,
        json=json_body,
        timeout=TIMEOUT,
    )
    if r.status_code == 402:
        raise QuotaExhausted("leadocean", reason="LeadOcean free allowance (1,000 records) used up — upgrade to continue")
    if r.status_code == 429:
        state = r.headers.get("X-Quota-State", "")
        if state:
            until = _parse_iso(r.headers.get("X-Quota-Reset"))
            raise QuotaExhausted("leadocean", until=until,
                                 reason=f"LeadOcean fair-use limit reached ({state})")
        if _retry:
            time.sleep(min(float(r.headers.get("Retry-After", "1") or 1), 5))
            return leadocean_request(method, path, params=params, json_body=json_body, _retry=False)
        raise QuotaExhausted("leadocean", until=datetime.now(timezone.utc) + timedelta(minutes=1),
                             reason="LeadOcean rate limit")
    if r.status_code == 503 and _retry:
        time.sleep(2)
        return leadocean_request(method, path, params=params, json_body=json_body, _retry=False)
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        print(f"  - leadocean: key rejected (HTTP {r.status_code}) — check LEADOCEAN_API_KEY")
        return None
    if r.status_code != 200:
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    credits = (body.get("meta") or {}).get("credits")
    _add_cost(int(credits) if isinstance(credits, (int, float)) else 1)
    return body if body.get("success", True) else None


def _lo_row_name(row):
    prof = row.get("profile_data") or {}
    first = prof.get("profile_first_name") or row.get("first_name") or ""
    last = prof.get("profile_last_name") or row.get("last_name") or ""
    full = prof.get("profile_full_name") or row.get("full_name") or f"{first} {last}"
    return _norm(first), _norm(last), _norm(full)


def _lo_pick_row(rows, first, last):
    """Best search row for this person: exact first+last, else full name containing both."""
    f, l = _norm(first), _norm(last)
    loose = None
    for row in rows:
        rf, rl, full = _lo_row_name(row)
        if rf == f and rl == l:
            return row
        if loose is None and f in full.split() and l in full.split():
            loose = row
    return loose


def _lo_person_id(row):
    return str(((row.get("meta") or {}).get("source_ids") or {}).get("person_id") or "") or None


def _lo_first_email(data):
    """/v2/people/email/work data: a dict, or a list (best first), or null."""
    items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    for item in items:
        if item and item.get("email"):
            return item["email"], str(item.get("status") or "").lower()
    return None, None


def leadocean(first, last, domain):
    """Name + domain -> work email via LeadOcean people search, then the work-email lookup."""
    body = leadocean_request("POST", "/v1/people/search", json_body={
        "q": f"{first} {last}",
        "domain": [domain],
        "hasEmail": True,   # only rows LeadOcean holds an email for
        "limit": 3,         # each returned row counts one record
    })
    rows = (body or {}).get("data") or []
    if isinstance(rows, dict):
        rows = rows.get("people") or rows.get("results") or []
    row = _lo_pick_row(rows, first, last)
    pid = _lo_person_id(row) if row else None
    if not pid:
        return None
    work = leadocean_request("GET", "/v2/people/email/work", params={"contact_id": pid})
    email, status = _lo_first_email((work or {}).get("data"))
    if not email:
        return None
    return email, status


# ---------------------------------------------------------------- providers
def hunter(first, last, domain):
    r = requests.get(
        "https://api.hunter.io/v2/email-finder",
        params={
            "domain": domain,
            "first_name": first,
            "last_name": last,
            "api_key": os.environ["HUNTER_API_KEY"],
        },
        timeout=TIMEOUT,
    )
    if r.status_code in (402, 429):
        raise QuotaExhausted("hunter")
    if r.status_code != 200:
        return None
    return (r.json().get("data") or {}).get("email")


def prospeo(first, last, domain):
    r = requests.post(
        "https://api.prospeo.io/enrich-person",
        headers={"X-KEY": os.environ["PROSPEO_API_KEY"], "Content-Type": "application/json"},
        json={
            "only_verified_email": True,  # only pay for emails Prospeo has verified
            "enrich_mobile": False,       # mobile costs 10x, keep it off
            "data": {"first_name": first, "last_name": last, "company_website": domain},
        },
        timeout=TIMEOUT,
    )
    if r.status_code == 429:
        raise QuotaExhausted("prospeo")
    try:
        body = r.json()
    except ValueError:
        return None
    if body.get("error"):
        if "CREDIT" in str(body.get("error_code", "")).upper():
            raise QuotaExhausted("prospeo")
        return None  # NO_MATCH etc.
    email = (body.get("person") or {}).get("email")
    if isinstance(email, dict):  # response nests the address under email.email
        email = email.get("email")
    return email or None


def apollo(first, last, domain):
    r = requests.post(
        "https://api.apollo.io/api/v1/people/match",
        headers={"x-api-key": os.environ["APOLLO_API_KEY"], "Content-Type": "application/json"},
        json={"first_name": first, "last_name": last, "domain": domain},
        timeout=TIMEOUT,
    )
    if r.status_code in (402, 429):
        raise QuotaExhausted("apollo")
    if r.status_code != 200:
        return None
    email = (r.json().get("person") or {}).get("email")
    if not email or any(p in email for p in PLACEHOLDER_EMAILS):
        return None
    return email


# (name, function, env var holding the key, default limit). A function returns None,
# an email string, or (email, provider_status) when the provider already verified it.
PROVIDERS = [
    ("leadocean", leadocean, "LEADOCEAN_API_KEY", 1000),
    ("apollo", apollo, "APOLLO_API_KEY", 50),
    ("prospeo", prospeo, "PROSPEO_API_KEY", 75),
    ("hunter", hunter, "HUNTER_API_KEY", 50),
]
DEFAULT_ORDER = "leadocean,apollo,prospeo,hunter"


def provider_order():
    """Provider names in waterfall order (PROVIDER_ORDER env), unknown names ignored."""
    known = [p[0] for p in PROVIDERS]
    wanted = [x.strip().lower() for x in os.getenv("PROVIDER_ORDER", DEFAULT_ORDER).split(",")]
    order = [n for n in dict.fromkeys(wanted) if n in known]
    return order + [n for n in known if n not in order]


def ordered_providers():
    by_name = {p[0]: p for p in PROVIDERS}
    return [by_name[n] for n in provider_order()]


# ---------------------------------------------------------------- verification
VALID = {"valid", "safe"}
RISKY = {"catch_all", "role_account", "unknown"}  # sendable with caution / manual review


def verify(email):
    """Reoon power mode (checks the actual inbox). Returns Reoon's status string."""
    if not os.getenv("REOON_API_KEY"):
        return "unknown"  # no verifier configured -> caller treats it as risky
    try:
        r = requests.get(
            "https://emailverifier.reoon.com/api/v1/verify",
            params={"email": email, "key": os.environ["REOON_API_KEY"], "mode": "power"},
            timeout=90,  # power mode waits on the recipient's mail server
        )
        return str(r.json().get("status", "unknown")).lower()
    except (requests.RequestException, ValueError):
        return "unknown"


# ---------------------------------------------------------------- quota tracking
def next_reset(day, today=None):
    today = today or date.today()
    d = date(today.year, today.month, day)
    if d <= today:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        d = date(y, m, day)
    return d


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS quotas (
            provider TEXT PRIMARY KEY, used INTEGER, monthly_limit INTEGER, resets_on TEXT);
        CREATE TABLE IF NOT EXISTS provider_pause (
            provider TEXT PRIMARY KEY, until TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS leads (
            first_name TEXT, last_name TEXT, domain TEXT, email TEXT, status TEXT,
            source TEXT, found_at TEXT, PRIMARY KEY (first_name, last_name, domain));
        """
    )
    today = date.today()
    for name, _, _, default_limit in PROVIDERS:
        up = name.upper()
        limit = int(os.getenv(f"{up}_LIMIT", default_limit))
        reset_day = min(int(os.getenv(f"{up}_RESET_DAY", "1")), 28)
        row = conn.execute("SELECT * FROM quotas WHERE provider=?", (name,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO quotas VALUES (?,?,?,?)",
                (name, 0, limit, next_reset(reset_day).isoformat()),
            )
        else:
            # Decide the reset inside the UPDATE itself. Writing back a `used` value read a moment
            # earlier lost every bump() another thread committed in between (db() runs for each
            # request and each parallel job row), so the counter drifted down and paid credits were
            # spent past monthly_limit. ISO dates compare correctly as strings.
            today_s = today.isoformat()
            conn.execute(
                "UPDATE quotas SET "
                "used = CASE WHEN ? >= resets_on THEN 0 ELSE used END, "
                "resets_on = CASE WHEN ? >= resets_on THEN ? ELSE resets_on END, "
                "monthly_limit = ? WHERE provider=?",
                (today_s, today_s, next_reset(reset_day).isoformat(), limit, name),
            )
    conn.commit()
    return conn


def paused_until(conn, provider):
    """(until_datetime, reason) while the provider's API asked us to back off, else None."""
    row = conn.execute("SELECT until, reason FROM provider_pause WHERE provider=?", (provider,)).fetchone()
    if row is None:
        return None
    until = _parse_iso(row["until"])
    if until is None or until <= datetime.now(timezone.utc):
        conn.execute("DELETE FROM provider_pause WHERE provider=?", (provider,))
        conn.commit()
        return None
    return until, row["reason"]


def has_quota(conn, provider):
    row = conn.execute("SELECT used, monthly_limit FROM quotas WHERE provider=?", (provider,)).fetchone()
    if row is None or row["used"] >= row["monthly_limit"]:
        return False
    return paused_until(conn, provider) is None


def bump(conn, provider, n=1):
    conn.execute("UPDATE quotas SET used = used + ? WHERE provider=?", (n, provider))
    conn.commit()


def mark_exhausted(conn, provider, until=None, reason=""):
    """until=None: out of credits until the counter resets. until=datetime: paused till then."""
    if until is not None:
        conn.execute("INSERT OR REPLACE INTO provider_pause VALUES (?,?,?)",
                     (provider, until.isoformat(), reason))
    else:
        conn.execute("UPDATE quotas SET used = monthly_limit WHERE provider=?", (provider,))
    conn.commit()
    if ON_EXHAUSTED is not None:
        try:
            ON_EXHAUSTED(provider, until, reason)
        except Exception:
            pass  # alerts are best-effort


def handle_exhausted(conn, exc):
    mark_exhausted(conn, exc.provider, exc.until, exc.reason)
    when = f" till {exc.until:%Y-%m-%d %H:%M} UTC" if exc.until else ""
    return f"  - {exc.provider}: {exc.reason or 'API reports no credits left'}{when} — falling back to the next provider"


def split_result(result):
    """Provider return value -> (email, provider_status or None)."""
    if not result:
        return None, None
    if isinstance(result, tuple):
        return result[0], (result[1] or None)
    return result, None


def provider_verdict(email, provider_status):
    """Reoon-style status for an email. Trusts LeadOcean "verified" unless LEADOCEAN_REVERIFY=1."""
    if provider_status in LEADOCEAN_VALID and os.getenv("LEADOCEAN_REVERIFY", "0") != "1":
        return "valid", f"{provider_status} by provider"
    status = verify(email)
    if status == "unknown" and provider_status:
        # No Reoon verdict: fall back on what the provider said.
        if provider_status == "catch_all_valid":
            return "catch_all", f"{provider_status} by provider (no Reoon verdict)"
        if provider_status in ("catch_all", "risky", "role", "unknown", "untested"):
            return "catch_all", f"{provider_status} by provider (no Reoon verdict)"
    return status, status


# ---------------------------------------------------------------- waterfall
def find_email(conn, first, last, domain):
    tried, fallback = set(), None
    for name, func, env_var, _ in ordered_providers():
        if not os.getenv(env_var):
            continue  # key not configured
        if not has_quota(conn, name):
            pause = paused_until(conn, name)
            print(f"  - {name}: paused till {pause[0]:%Y-%m-%d %H:%M} UTC, skipping" if pause
                  else f"  - {name}: quota used up, skipping")
            continue
        COST.n = None
        try:
            email, provider_status = split_result(func(first, last, domain))
        except QuotaExhausted as exc:
            exc.provider = name
            print(handle_exhausted(conn, exc))
            continue
        except requests.RequestException as exc:
            print(f"  - {name}: network error ({exc})")
            continue
        finally:
            spent = getattr(COST, "n", None)
            if spent:
                bump(conn, name, spent)  # provider told us what this call really cost

        if not email:
            print(f"  - {name}: no match")
            continue
        if spent is None:
            bump(conn, name)  # providers charge on a match; sync with the real dashboard now and then
        email = email.strip().lower()
        if email in tried:
            continue
        tried.add(email)

        status, note = provider_verdict(email, provider_status)
        print(f"  - {name}: {email} -> {note}")
        if status in VALID:
            return email, "valid", name
        if status in RISKY and fallback is None:
            fallback = (email, "risky", name)
        # invalid / disposable / spamtrap etc. -> try the next provider

    return fallback or (None, "not_found", None)


def run(path, out_path):
    conn = db()
    results = []
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for i, row in enumerate(rows, 1):
        first = row["first_name"].strip()
        last = row["last_name"].strip()
        domain = row["domain"].strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").strip("/")
        print(f"[{i}/{len(rows)}] {first} {last} @ {domain}")

        cached = conn.execute(
            "SELECT email, status, source FROM leads WHERE first_name=? AND last_name=? AND domain=? AND status='valid'",
            (first, last, domain),
        ).fetchone()
        if cached:
            print("  = already found, skipping")
            email, status, source = cached["email"], cached["status"], cached["source"]
        else:
            email, status, source = find_email(conn, first, last, domain)
            conn.execute(
                "INSERT OR REPLACE INTO leads VALUES (?,?,?,?,?,?,?)",
                (first, last, domain, email, status, source, date.today().isoformat()),
            )
            conn.commit()
        results.append({**row, "email": email or "", "status": status, "source": source or ""})
        time.sleep(0.3)

    fields = list(rows[0].keys()) + ["email", "status", "source"]
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(results)
    counts = {s: sum(r["status"] == s for r in results) for s in ("valid", "risky", "not_found")}
    print(f"\nDone -> {out_path}  {counts}")


def show_quota():
    conn = db()
    print(f"{'provider':<10} {'used':>5} {'limit':>6}  resets_on")
    for r in conn.execute("SELECT * FROM quotas"):
        print(f"{r['provider']:<10} {r['used']:>5} {r['monthly_limit']:>6}  {r['resets_on']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="process a CSV of leads")
    p_run.add_argument("csv")
    p_run.add_argument("-o", "--out", default="results.csv")
    sub.add_parser("quota", help="show quota usage")
    args = ap.parse_args()
    if args.cmd == "run":
        if not (os.getenv("REOON_API_KEY") or os.getenv("LEADOCEAN_API_KEY")):
            sys.exit("Set REOON_API_KEY or LEADOCEAN_API_KEY in .env")
        run(args.csv, args.out)
    else:
        show_quota()
