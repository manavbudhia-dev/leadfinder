"""
Lead Finder web app: Flask API + vanilla JS frontend, production-ready.

Local dev:   python app.py            -> http://127.0.0.1:5000 (no auth)
Production:  gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:8000 app:app
             (public server par sign-in zaruri: Google / email code / APP_PASSWORD)

Env:
    SECRET_KEY / DATA_DIR / DB_PATH                  (basic)
    ALLOWED_EMAILS / GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / APP_PASSWORD  (sign-in, see auth.py)
    RESEND_API_KEY / RESEND_FROM / NOTIFY_EMAIL      (login codes + alerts, see notify.py)
    LEADOCEAN_API_KEY / PROVIDER_ORDER               (lead sources, see lead_pipeline.py)
    PATTERN_GUESS / PUSH_VALID / WEBHOOK_URL         (features)
    PARALLEL_LEADS=3            batch concurrency
    PROVIDER_MIN_INTERVAL=0.5   per-provider rate limit (seconds)
    BACKUP_HOURS=24 / BACKUP_KEEP=7                  SQLite auto-backup
    TRUST_PROXY=1               reverse proxy ke peeche (X-Forwarded-*)
    OUTREACH_PROVIDER / OUTREACH_API_KEY / OUTREACH_CAMPAIGN
    GOOGLE_SERVICE_ACCOUNT_JSON                      Sheets writeback
"""
import contextlib
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta

# lead_pipeline DB_PATH import-time par padhta hai, isliye pehle set karo
os.environ.setdefault("DB_PATH", os.path.join(os.getenv("DATA_DIR", "."), "leads.db"))

import requests
from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix

import auth
import backup
import jobs
import lead_pipeline as lp
import linkedin
import notify
import outreach
import places
import instagram
import settings_store
import sheets
import throttle

app = Flask(__name__, static_folder="static", static_url_path="")
APP_VERSION = "2026.12.19-outreach"
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or os.urandom(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB CSV cap
app.config["PERMANENT_SESSION_LIFETIME"] = auth.SESSION_LIFETIME
# HTTPS ke peeche (Caddy/nginx) cookie sirf https par jaaye
app.config["SESSION_COOKIE_SECURE"] = os.getenv("COOKIE_SECURE", os.getenv("TRUST_PROXY", "0")) == "1"
if os.getenv("TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.register_blueprint(auth.bp)

# lp.db() reads-then-inserts quota rows; concurrent requests would race on a
# fresh database. Deploy with ONE gunicorn worker + threads.
DB_LOCK = jobs.DB_LOCK

EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_meta (
    first_name TEXT, last_name TEXT, domain TEXT,
    pipeline TEXT DEFAULT '', tags TEXT DEFAULT '', notes TEXT DEFAULT '',
    updated_at TEXT, score INTEGER, PRIMARY KEY (first_name, last_name, domain));
CREATE TABLE IF NOT EXISTS api_tokens (
    id TEXT PRIMARY KEY, name TEXT, token_hash TEXT, created_at TEXT, last_used TEXT);
CREATE TABLE IF NOT EXISTS outreach_steps (
    first_name TEXT, last_name TEXT, domain TEXT, followed_at TEXT, dm_at TEXT, followup_at TEXT,
    replied_at TEXT, stopped_at TEXT, PRIMARY KEY (first_name, last_name, domain));
CREATE TABLE IF NOT EXISTS app_kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, name TEXT, csv_url TEXT, interval_hours REAL,
    sheet_id TEXT, enabled INTEGER, last_run TEXT, last_job_id TEXT);
"""

KEY_ENVS = ["LEADOCEAN_API_KEY", "REOON_API_KEY", "APOLLO_API_KEY", "PROSPEO_API_KEY", "HUNTER_API_KEY",
            "GOOGLE_PLACES_API_KEY", "IG_USER_ID", "IG_GRAPH_TOKEN"]
PUBLIC_PATHS = {"/login", "/api/login", "/healthz", "/style.css"} | auth.PUBLIC_PATHS
PIPELINE_VALUES = {"", "contacted", "replied", "interested", "closed"}
LOGIN_MAX_FAILS = 5
LOGIN_LOCKOUT_SECONDS = 900

_login_fails = {}  # ip -> [count, locked_until_monotonic]
_login_lock = threading.Lock()


_meta_migrated = False


def db():
    global _meta_migrated
    with DB_LOCK:
        conn = lp.db()
        conn.executescript(EXTRA_SCHEMA + CHANNELS_SCHEMA)
        if not _meta_migrated:
            # Older databases have lead_meta without the score column.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(lead_meta)")}
            if "score" not in cols:
                conn.execute("ALTER TABLE lead_meta ADD COLUMN score INTEGER")
                conn.commit()
            _meta_migrated = True
    return conn


# ------------------------------------------------------------------ lead score
# A lead's score (0-100) is set by hand (Hot / Warm / Cold) or by an inbound
# source (website chat sends its own score); otherwise it is worked out from
# what we know: a verified email, how far along the pipeline it is, inbound.
STATUS_POINTS = {"valid": 40, "phone": 30, "risky": 20, "social": 15}
STAGE_POINTS = {"contacted": 10, "interested": 35, "replied": 45}
TEMP_SCORE = {"hot": 85, "warm": 55, "cold": 20}


def auto_score(row):
    if row.get("pipeline") == "closed":
        return 100
    inbound = "inbound" in [t.strip() for t in (row.get("tags") or "").split(",")]
    stage = row.get("pipeline")
    # An inbound lead was already interested before you emailed it, so "contacted" must not lower its score.
    stage_pts = STAGE_POINTS["interested"] if stage == "contacted" and inbound else STAGE_POINTS.get(stage, 0)
    pts = STATUS_POINTS.get(row.get("status"), 0) + stage_pts + (15 if inbound else 0)
    return min(100, pts)


def score_temp(score):
    return "hot" if score >= 70 else "warm" if score >= 40 else "cold"


def add_score(row):
    manual = row.pop("score_set", None)
    row["score_auto"] = manual is None
    row["score"] = auto_score(row) if manual is None else max(0, min(100, int(manual)))
    row["temp"] = score_temp(row["score"])
    return row


def lead_key(body):
    """(first, last, domain) of a lead from a request body. Last name may be empty
    (inbound leads with one name), first name and domain may not."""
    first = str(body.get("first_name", "")).strip()
    last = str(body.get("last_name", "")).strip()
    domain = clean_domain(body.get("domain", ""))
    return (first, last, domain) if first and domain else None


auth_enabled = auth.auth_enabled
is_authed = auth.is_authed


def _bearer_token_ok():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    token_hash = hashlib.sha256(header[7:].strip().encode()).hexdigest()
    conn = db()
    try:
        row = conn.execute("SELECT id, last_used FROM api_tokens WHERE token_hash=?", (token_hash,)).fetchone()
        if row is None:
            return False
        now = datetime.now()
        last = row["last_used"]
        if not last or (now - datetime.fromisoformat(last)).total_seconds() > 60:
            conn.execute("UPDATE api_tokens SET last_used=? WHERE id=?", (now.isoformat(timespec="seconds"), row["id"]))
            conn.commit()
        return True
    finally:
        conn.close()


@app.before_request
def require_login():
    if request.path in PUBLIC_PATHS:
        return None
    if is_authed():
        return None
    if request.path.startswith("/api/") and _bearer_token_ok():
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Please sign in.", "login": True}), 401
    return redirect("/login")


def clean_domain(d):
    d = str(d).strip().lower()
    for prefix in ("https://", "http://", "www."):
        d = d.removeprefix(prefix)
    return d.strip("/")


def pattern_enabled():
    # Guesses ko verify karne ke liye Reoon chahiye
    return os.getenv("PATTERN_GUESS", "1") == "1" and bool(os.getenv("REOON_API_KEY"))


def pattern_first():
    # Default: providers (LeadOcean) pehle, guess sirf aakhri fallback — Reoon credits bachte hain
    return os.getenv("PATTERN_FIRST", "0") == "1"


def keys_ready():
    if not (os.getenv("REOON_API_KEY") or os.getenv("LEADOCEAN_API_KEY")):
        return "Add your LeadOcean key (or a Reoon key) on the API keys page first."
    if not pattern_enabled() and not any(os.getenv(env) for _, _, env, _ in lp.PROVIDERS):
        return "Add at least one source key (LeadOcean, Apollo, Prospeo or Hunter) on the API keys page."
    return None


def pattern_guesses(first, last, domain):
    f, l = first.lower(), last.lower()
    locals_ = [f"{f}.{l}", f, f"{f[0]}{l}", f"{f}{l[0]}", f"{f}{l}", f"{f}_{l}"]
    seen, out = set(), []
    for x in locals_:
        if x not in seen:
            seen.add(x)
            out.append(f"{x}@{domain}")
    return out


def push_webhook(payload, force=False):
    url = os.getenv("WEBHOOK_URL", "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return False, "Webhook URL set nahi hai."
    if not force and os.getenv("PUSH_VALID") != "1":
        return False, "Auto-push off hai."
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.ok, f"HTTP {r.status_code}"
    except requests.RequestException as exc:
        return False, str(exc)


def lead_payload(first, last, domain, email, source):
    return {"event": "lead.valid", "first_name": first, "last_name": last,
            "domain": domain, "email": email, "source": source,
            "found_at": datetime.now().isoformat(timespec="seconds")}


def save_lead(conn, first, last, domain, email, status, source):
    conn.execute(
        "INSERT OR REPLACE INTO leads VALUES (?,?,?,?,?,?,?)",
        (first, last, domain, email, status, source, datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    if status == "valid" or (status == "risky" and os.getenv("PUSH_ONLY_VALID", "1") == "0"):
        ok, info = push_webhook(lead_payload(first, last, domain, email, source))
        if os.getenv("PUSH_VALID") == "1":
            return f"  - webhook push: {'ok' if ok else 'FAIL'} ({info})\n"
    return ""


def process_lead(conn, first, last, domain):
    """Cache -> free pattern-guess -> paid waterfall -> save -> webhook."""
    cached = conn.execute(
        "SELECT email, status, source FROM leads WHERE lower(first_name)=lower(?) AND lower(last_name)=lower(?) "
        "AND domain=? AND status='valid'",
        (first, last, domain),
    ).fetchone()
    if cached:
        return cached["email"], cached["status"], cached["source"], "Already found earlier, so no credits were used."

    log = io.StringIO()
    email = status = source = None
    fallback = None
    def guess():
        nonlocal email, status, source, fallback
        for g in pattern_guesses(first, last, domain):
            st = lp.verify(g)
            print(f"  - pattern: {g} -> {st}")
            if st in lp.VALID:
                email, status, source = g, "valid", "pattern"
                return
            if st in lp.RISKY and fallback is None:
                fallback = (g, "risky", "pattern")

    def providers():
        nonlocal email, status, source, fallback
        e2, s2, src2 = lp.find_email(conn, first, last, domain)
        if s2 == "valid":
            email, status, source = e2, s2, src2
        elif s2 == "risky" and fallback is None:
            fallback = (e2, s2, src2)

    with contextlib.redirect_stdout(log):
        steps = [guess, providers] if pattern_first() else [providers, guess]
        for step in steps:
            if step is guess and not pattern_enabled():
                continue
            step()
            if email is not None:
                break
    if email is None and fallback is not None:
        email, status, source = fallback
    if email is None:
        status = "not_found"
    log.write(save_lead(conn, first, last, domain, email, status, source))
    return email, status, source, log.getvalue()


def reverify_row(conn, row):
    lead = conn.execute(
        "SELECT * FROM leads WHERE first_name=? AND last_name=? AND domain=?",
        (row["first_name"], row["last_name"], row["domain"]),
    ).fetchone()
    email = (row.get("email_in") or (lead["email"] if lead else "") or "").strip()
    if not email:
        return "", "not_found", "", "There was no email to re-check."
    st = lp.verify(email)
    if st in lp.VALID:
        status = "valid"
    elif st in lp.RISKY:
        status = "risky"
    else:
        status, email = "not_found", ""
    source = lead["source"] if lead else ""
    save_lead(conn, row["first_name"], row["last_name"], row["domain"], email, status, source)
    return email, status, source, f"re-verify: {email or '(invalid)'} -> {st}"


def job_process(conn, kind, row):
    if kind == "reverify":
        return reverify_row(conn, row)
    return process_lead(conn, row["first_name"].strip(), row["last_name"].strip(),
                        clean_domain(row["domain"]))


def pause_check(conn):
    if pattern_enabled():
        return None  # guesses chalte rehte hain, Reoon credits alag hain
    configured = [name for name, _, env, _ in lp.PROVIDERS if os.getenv(env)]
    if configured and not any(lp.has_quota(conn, n) for n in configured):
        return "All source credits are used up, so the job is paused. Press Resume after they reset."
    return None


# ------------------------------------------------------------------ schedules
def run_schedule(schedule_id):
    conn = db()
    try:
        s = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
    finally:
        conn.close()
    if s is None:
        return None, "Schedule not found."
    try:
        r = requests.get(s["csv_url"], timeout=60)
        r.raise_for_status()
        rows = parse_csv_rows(r.text)
    except (requests.RequestException, ValueError) as exc:
        return None, f"CSV fetch/parse fail: {exc}"
    if not rows:
        return None, "The CSV file is empty."
    job_id = jobs.create_job("batch", rows, f"schedule:{s['name']}")
    conn = db()
    try:
        conn.execute("UPDATE schedules SET last_run=?, last_job_id=? WHERE id=?",
                     (datetime.now().isoformat(timespec="seconds"), job_id, schedule_id))
        conn.commit()
    finally:
        conn.close()
    jobs.ensure_worker(job_process, pause_check, on_job_done)
    return job_id, None


def scheduler_tick():
    conn = db()
    try:
        schedules = [dict(r) for r in conn.execute("SELECT * FROM schedules WHERE enabled=1")]
    finally:
        conn.close()
    now = datetime.now()
    for s in schedules:
        last = s["last_run"]
        if last and now - datetime.fromisoformat(last) < timedelta(hours=s["interval_hours"]):
            continue
        run_schedule(s["id"])


def _scheduler_loop():
    while True:
        time.sleep(float(os.getenv("SCHEDULER_INTERVAL", "300")))
        try:
            scheduler_tick()
            auth.cleanup_codes()
        except Exception:
            pass  # scheduler best-effort hai


def on_job_done(job_id):
    """Schedule-linked job khatam -> results Google Sheet mein append."""
    conn = db()
    try:
        s = conn.execute("SELECT * FROM schedules WHERE last_job_id=?", (job_id,)).fetchone()
    finally:
        conn.close()
    job = jobs.get_job(job_id)
    if job is not None:
        notify.on_job_done(job)
    if s is None or not s["sheet_id"] or job is None:
        return
    rows = [r for r in job["rows"] if r["state"] == "done"]
    if not rows:
        return
    header = ["first_name", "last_name", "domain", "email", "status", "source"]
    values = [header] + [[r.get(c, "") for c in header] for r in rows]
    ok, info = sheets.append_rows(s["sheet_id"], values)
    print(f"[schedule:{s['name']}] sheet writeback: {'ok' if ok else 'FAIL'} ({info})")


settings_store.load_into_env()
throttle.wrap_providers()
lp.ON_EXHAUSTED = notify.on_provider_exhausted
jobs.ON_PAUSED = notify.on_job_paused
with DB_LOCK:
    _init_conn = lp.db()
_init_conn.executescript(EXTRA_SCHEMA)
_init_conn.close()
jobs.recover_interrupted()
jobs.ensure_worker(job_process, pause_check, on_job_done)
backup.start()
threading.Thread(target=_scheduler_loop, name="scheduler", daemon=True).start()


# ------------------------------------------------------------------ auth
@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "version": APP_VERSION})


@app.after_request
def _no_stale_ui(resp):
    # Page/JS/CSS hamesha revalidate ho, taaki redeploy ke baad naya design turant dikhe.
    if request.path in ("/", "/login") or request.path.endswith((".html", ".js", ".css")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/login")
def login_page():
    if is_authed():
        return redirect("/")
    return send_from_directory(app.static_folder, "login.html")


@app.post("/api/login")
def login():
    if not auth_enabled():
        session["auth"] = True
        return jsonify({"ok": True})
    if not auth.password_enabled():
        return jsonify({"error": "Password sign-in is off. Use Google or an email code."}), 400
    ip = request.remote_addr or "?"
    with _login_lock:
        count, locked_until = _login_fails.get(ip, (0, 0.0))
        if time.monotonic() < locked_until:
            wait = int(locked_until - time.monotonic())
            return jsonify({"error": f"Too many wrong attempts. Try again in {wait}s."}), 429
    body = request.get_json(silent=True) or {}
    password = str(body.get("password", ""))
    if hmac.compare_digest(password.encode(), os.environ["APP_PASSWORD"].encode()):
        with _login_lock:
            _login_fails.pop(ip, None)
        auth.sign_in("", method="password")
        return jsonify({"ok": True})
    with _login_lock:
        # Re-read under the lock: the count read above is stale once other requests from the same
        # address failed meanwhile, and parallel guesses would all write the same count + 1 and
        # never reach the lockout.
        count, locked_until = _login_fails.get(ip, (0, 0.0))
        count += 1
        locked = time.monotonic() + LOGIN_LOCKOUT_SECONDS if count >= LOGIN_MAX_FAILS else locked_until
        _login_fails[ip] = (count, locked)
    time.sleep(1)  # brute force slow karo
    return jsonify({"error": "Wrong password."}), 401


NOTIF_STATES = ("read", "dismissed")


def _notif_user():
    return session.get("email", "") or ""


def _notif_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS notif_state (
        user TEXT, id TEXT, state TEXT, at TEXT, PRIMARY KEY (user, id))""")


@app.get("/api/notifications/state")
def notif_state():
    """Read/dismissed notification ids for this user — shared across all their devices."""
    conn = db()
    try:
        _notif_table(conn)
        rows = conn.execute("SELECT id, state FROM notif_state WHERE user=? ORDER BY at DESC LIMIT 500",
                            (_notif_user(),)).fetchall()
    finally:
        conn.close()
    out = {k: [] for k in NOTIF_STATES}
    for r in rows:
        out[r["state"]].append(r["id"])
    return jsonify(out)


@app.post("/api/notifications/state")
def notif_state_set():
    body = request.get_json(silent=True) or {}
    state = body.get("state", "read")
    ids = [str(x)[:200] for x in (body.get("ids") or []) if str(x).strip()][:200]
    if state not in NOTIF_STATES:
        return jsonify({"error": "state must be read or dismissed"}), 400
    conn = db()
    try:
        _notif_table(conn)
        now = datetime.now().isoformat(timespec="seconds")
        for nid in ids:
            # dismissed wins over read; read never downgrades dismissed
            if state == "read":
                conn.execute("INSERT OR IGNORE INTO notif_state VALUES (?,?,?,?)", (_notif_user(), nid, state, now))
            else:
                conn.execute("INSERT OR REPLACE INTO notif_state VALUES (?,?,?,?)", (_notif_user(), nid, state, now))
        # keep the table small
        conn.execute("""DELETE FROM notif_state WHERE user=? AND id NOT IN
            (SELECT id FROM notif_state WHERE user=? ORDER BY at DESC LIMIT 500)""", (_notif_user(), _notif_user()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "count": len(ids)})


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ------------------------------------------------------------------ API tokens
@app.get("/api/tokens")
def list_tokens():
    conn = db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, name, created_at, last_used FROM api_tokens ORDER BY created_at DESC")]
    finally:
        conn.close()
    return jsonify(rows)


@app.post("/api/tokens")
def create_token():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip() or "token"
    token = "lf_" + secrets.token_urlsafe(32)
    conn = db()
    try:
        conn.execute("INSERT INTO api_tokens VALUES (?,?,?,?,?)",
                     (secrets.token_hex(6), name, hashlib.sha256(token.encode()).hexdigest(),
                      datetime.now().isoformat(timespec="seconds"), None))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"token": token, "name": name})  # plaintext sirf ek baar dikhta hai


@app.delete("/api/tokens/<token_id>")
def delete_token(token_id):
    conn = db()
    try:
        conn.execute("DELETE FROM api_tokens WHERE id=?", (token_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# ------------------------------------------------------------------ settings
@app.get("/api/settings")
def get_settings():
    return jsonify({
        "keys": {env: bool(os.getenv(env)) for env in KEY_ENVS},
        "limits": {
            name: int(os.getenv(f"{name.upper()}_LIMIT", default))
            for name, _, _, default in lp.PROVIDERS
        },
        "auth": auth_enabled(),
        "login": {"google": auth.google_enabled(), "email": auth.email_login_enabled(),
                  "password": auth.password_enabled(), "allowed": auth.allowed_list()},
        "provider_order": lp.provider_order(),
        "places_limit": places.limit(),
        "flags": {"pattern_guess": os.getenv("PATTERN_GUESS", "1") == "1",
                  "pattern_first": pattern_first(),
                  "leadocean_reverify": os.getenv("LEADOCEAN_REVERIFY", "0") == "1",
                  "push_valid": os.getenv("PUSH_VALID") == "1",
                  "push_only_valid": os.getenv("PUSH_ONLY_VALID", "1") != "0"},
        "notify": {"key_set": bool(os.getenv("RESEND_API_KEY", "").strip()),
                   "from": os.getenv("RESEND_FROM", ""),
                   "to": os.getenv("NOTIFY_EMAIL", ""),
                   "events": [e for e in notify.ALL_EVENTS if notify.event_enabled(e)]},
        "webhook_set": bool(os.getenv("WEBHOOK_URL", "").strip()),
        "leads_hook_set": bool(os.getenv("LEADS_HOOK_URL", "").strip()),
        "outreach": {
            "provider": os.getenv("OUTREACH_PROVIDER", "instantly"),
            "campaign": os.getenv("OUTREACH_CAMPAIGN", ""),
            "key_set": bool(os.getenv("OUTREACH_API_KEY", "").strip()),
            "enabled": os.getenv("OUTREACH_ENABLED", "1") != "0",
        },
    })


@app.post("/api/settings")
def save_settings():
    body = request.get_json(silent=True) or {}
    persisted = {}
    for env in KEY_ENVS:
        if env in body.get("keys", {}):
            val = str(body["keys"][env]).strip()
            if val:
                os.environ[env] = val
            else:
                os.environ.pop(env, None)
            persisted[env] = val
    for name, _, _, _ in lp.PROVIDERS:
        limit_env = f"{name.upper()}_LIMIT"
        if name in body.get("limits", {}):
            try:
                n = max(0, int(body["limits"][name]))
            except (TypeError, ValueError):
                return jsonify({"error": f"{name} limit must be a number."}), 400
            os.environ[limit_env] = str(n)
            persisted[limit_env] = str(n)
    if "places_limit" in body:
        try:
            n = max(0, int(body["places_limit"]))
        except (TypeError, ValueError):
            return jsonify({"error": "Google Maps limit must be a number."}), 400
        os.environ["PLACES_LIMIT"] = str(n)
        persisted["PLACES_LIMIT"] = str(n)
    if "provider_order" in body:
        order = body["provider_order"]
        if isinstance(order, str):
            order = order.split(",")
        known = {p[0] for p in lp.PROVIDERS}
        names = [str(x).strip().lower() for x in order if str(x).strip()]
        bad = [n for n in names if n not in known]
        if bad:
            return jsonify({"error": f"Unknown provider: {', '.join(bad)}. Use: {', '.join(sorted(known))}."}), 400
        val = ",".join(dict.fromkeys(names))
        os.environ["PROVIDER_ORDER"] = val
        persisted["PROVIDER_ORDER"] = val
    nc = body.get("notify", {})
    if "api_key" in nc:
        val = str(nc["api_key"]).strip()
        if val and not val.startswith("re_"):
            return jsonify({"error": "A Resend API key starts with re_."}), 400
        if val:
            os.environ["RESEND_API_KEY"] = val
        else:
            os.environ.pop("RESEND_API_KEY", None)
        persisted["RESEND_API_KEY"] = val
    if "from" in nc:
        val = str(nc["from"]).strip()
        if val and "@" not in val:
            return jsonify({"error": "The From address needs an email, e.g. LeadFinder <alerts@yourdomain.com>."}), 400
        os.environ["RESEND_FROM"] = val
        persisted["RESEND_FROM"] = val
    if "to" in nc:
        val = ",".join(x.strip() for x in str(nc["to"]).split(",") if x.strip())
        if any("@" not in x for x in val.split(",") if x):
            return jsonify({"error": "Alert emails must be valid addresses separated by commas."}), 400
        os.environ["NOTIFY_EMAIL"] = val
        persisted["NOTIFY_EMAIL"] = val
    if "events" in nc:
        val = ",".join(e for e in nc["events"] if e in notify.ALL_EVENTS)
        os.environ["NOTIFY_EVENTS"] = val
        persisted["NOTIFY_EVENTS"] = val
    for flag, env in [("pattern_guess", "PATTERN_GUESS"), ("push_valid", "PUSH_VALID"),
                      ("pattern_first", "PATTERN_FIRST"), ("leadocean_reverify", "LEADOCEAN_REVERIFY"),
                      ("push_only_valid", "PUSH_ONLY_VALID")]:
        if flag in body.get("flags", {}):
            val = "1" if body["flags"][flag] else "0"
            os.environ[env] = val
            persisted[env] = val
    if "webhook_url" in body:
        url = str(body["webhook_url"]).strip()
        if url and not url.startswith(("http://", "https://")):
            return jsonify({"error": "The webhook URL must start with http:// or https://."}), 400
        if url:
            os.environ["WEBHOOK_URL"] = url
        else:
            os.environ.pop("WEBHOOK_URL", None)
        persisted["WEBHOOK_URL"] = url
    if "leads_hook_url" in body:  # the n8n Lead Router (set by Autopilot's one-click setup)
        url = str(body["leads_hook_url"] or "").strip()
        if url and not url.startswith(("http://", "https://")):
            return jsonify({"error": "The Lead Router URL must start with https://."}), 400
        if url:
            os.environ["LEADS_HOOK_URL"] = url
        else:
            os.environ.pop("LEADS_HOOK_URL", None)
        persisted["LEADS_HOOK_URL"] = url
    oc = body.get("outreach", {})
    if "provider" in oc:
        if oc["provider"] not in ("instantly", "smartlead", "lemlist"):
            return jsonify({"error": "Platform must be Instantly, Smartlead or lemlist."}), 400
        os.environ["OUTREACH_PROVIDER"] = oc["provider"]
        persisted["OUTREACH_PROVIDER"] = oc["provider"]
    if "enabled" in oc:
        val = "1" if oc["enabled"] else "0"
        os.environ["OUTREACH_ENABLED"] = val
        persisted["OUTREACH_ENABLED"] = val
    if "campaign" in oc:
        val = str(oc["campaign"]).strip()
        if val:
            os.environ["OUTREACH_CAMPAIGN"] = val
        else:
            os.environ.pop("OUTREACH_CAMPAIGN", None)
        persisted["OUTREACH_CAMPAIGN"] = val
    if "api_key" in oc:
        val = str(oc["api_key"]).strip()
        if val:
            os.environ["OUTREACH_API_KEY"] = val
        else:
            os.environ.pop("OUTREACH_API_KEY", None)
        persisted["OUTREACH_API_KEY"] = val
    if persisted:
        with DB_LOCK:
            settings_store.save(persisted)
    return get_settings()


# ------------------------------------------------------------------ single lead
@app.post("/api/find")
def find_one():
    body = request.get_json(silent=True) or {}
    linkedin_url = str(body.get("linkedin_url", "")).strip()

    if linkedin_url:
        if not linkedin_url.startswith(("http://", "https://")):
            return jsonify({"error": "The LinkedIn URL must start with https://."}), 400
        if not any(os.getenv(env) for env in linkedin.LOOKUP_KEYS):
            return jsonify({"error": "LinkedIn search needs a LeadOcean, Apollo or Prospeo key (API keys page)."}), 400
        if not (os.getenv("REOON_API_KEY") or os.getenv("LEADOCEAN_API_KEY")):
            return jsonify({"error": "Add your Reoon key first (API keys page)."}), 400
        conn = db()
        try:
            person, status, source, logs = linkedin.find_by_linkedin(conn, linkedin_url)
            if person is None:
                return jsonify({"email": None, "status": "not_found", "source": None,
                                "log": "\n".join(logs)})
            first, last = person["first_name"] or "", person["last_name"] or ""
            domain = clean_domain(person["domain"]) or person["email"].split("@")[1]
            extra = save_lead(conn, first, last, domain, person["email"], status, source)
        finally:
            conn.close()
        return jsonify({"email": person["email"], "status": status, "source": source,
                        "first_name": first, "last_name": last, "domain": domain,
                        "log": "\n".join(logs) + extra})

    first = str(body.get("first_name", "")).strip()
    last = str(body.get("last_name", "")).strip()
    domain = clean_domain(body.get("domain", ""))
    if not (first and last and domain):
        return jsonify({"error": "Fill in first name, last name and company website (or paste a LinkedIn URL)."}), 400
    err = keys_ready()
    if err:
        return jsonify({"error": err}), 400
    conn = db()
    try:
        email, status, source, log = process_lead(conn, first, last, domain)
        saved = conn.execute(
            "SELECT first_name, last_name FROM leads WHERE lower(first_name)=lower(?) AND lower(last_name)=lower(?) "
            "AND domain=? ORDER BY (first_name=? AND last_name=?) DESC, found_at DESC LIMIT 1",
            (first, last, domain, first, last)).fetchone()
    finally:
        conn.close()
    if saved:
        first, last = saved["first_name"], saved["last_name"]
    return jsonify({"email": email, "status": status, "source": source, "log": log,
                    "first_name": first, "last_name": last, "domain": domain})


# ------------------------------------------------------------------ batch jobs
def parse_csv_rows(text):
    reader = csv.DictReader(io.StringIO(text))
    fields = [(c or "").strip().lower() for c in (reader.fieldnames or [])]
    missing = {"first_name", "last_name", "domain"} - set(fields)
    if missing:
        raise ValueError(f"Ye columns missing hain: {', '.join(sorted(missing))}")
    return [{(k or "").strip().lower(): (v or "") for k, v in raw.items()} for raw in reader]


@app.post("/api/jobs")
def create_batch_job():
    up = request.files.get("file")
    if up is None:
        return jsonify({"error": "No CSV file was uploaded."}), 400
    try:
        rows = parse_csv_rows(up.read().decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as exc:
        return jsonify({"error": str(exc) or "CSV padhi nahi ja saki."}), 400
    if not rows:
        return jsonify({"error": "The CSV file is empty."}), 400
    err = keys_ready()
    if err:
        return jsonify({"error": err}), 400
    job_id = jobs.create_job("batch", rows, up.filename or "leads.csv")
    jobs.ensure_worker(job_process, pause_check, on_job_done)
    return jsonify({"job_id": job_id, "total": len(rows)})


@app.get("/api/jobs")
def list_jobs():
    return jsonify(jobs.list_jobs())


@app.get("/api/jobs/<job_id>")
def get_job(job_id):
    job = jobs.get_job(job_id)
    if job is None:
        return jsonify({"error": "Job not found."}), 404
    return jsonify(job)


@app.post("/api/jobs/<job_id>/resume")
def resume_job(job_id):
    body = request.get_json(silent=True) or {}
    if not jobs.resume_job(job_id, include_not_found=bool(body.get("include_not_found"))):
        return jsonify({"error": "Job not found."}), 404
    jobs.ensure_worker(job_process, pause_check, on_job_done)
    return jsonify({"ok": True})


# ------------------------------------------------------------------ history + CRM
def history_rows(q, status, pipeline="", temp="", limit=0, channel=""):
    sql = ("SELECT l.*, COALESCE(m.pipeline,'') pipeline, COALESCE(m.tags,'') tags, "
           "COALESCE(m.notes,'') notes, m.score score_set FROM leads l LEFT JOIN lead_meta m "
           "ON l.first_name=m.first_name AND l.last_name=m.last_name AND l.domain=m.domain WHERE 1=1")
    params = []
    if status:
        sql += " AND l.status=?"
        params.append(status)
    if pipeline:
        sql += " AND COALESCE(m.pipeline,'')=?"
        params.append("" if pipeline == "none" else pipeline)
    if channel == "website":
        sql += " AND l.source LIKE 'website%'"
    elif channel == "finder":
        sql += " AND l.source IN ('leadocean','apollo','prospeo','hunter','pattern','cache','')"
    elif channel in ("instagram", "whatsapp", "linkedin", "gmaps"):
        sql += (" AND (l.source=? OR EXISTS (SELECT 1 FROM lead_channels c WHERE c.channel=? AND "
                "c.first_name=l.first_name AND c.last_name=l.last_name AND c.domain=l.domain))")
        params += [channel, channel]
    if q:
        sql += (" AND (l.first_name LIKE ? OR l.last_name LIKE ? OR l.domain LIKE ? OR l.email LIKE ? "
                "OR m.tags LIKE ? OR (l.first_name || ' ' || l.last_name) LIKE ?)")
        params += [f"%{q}%"] * 6
    sql += " ORDER BY l.found_at DESC"
    conn = db()
    try:
        rows = [add_score(dict(r)) for r in conn.execute(sql, params)]
        chans = lead_channels(conn)
        for r in rows:
            r["channels"] = chans.get((r["first_name"], r["last_name"], r["domain"]), [])
    finally:
        conn.close()
    if temp in TEMP_SCORE:
        rows = [r for r in rows if r["temp"] == temp]
    return rows[:limit] if limit > 0 else rows


def _int_arg(name, default=0):
    try:
        return max(0, int(request.args.get(name, default)))
    except (TypeError, ValueError):
        return default


@app.get("/api/history")
def history():
    return jsonify(history_rows(request.args.get("q", "").strip(),
                                request.args.get("status", "").strip(),
                                request.args.get("pipeline", "").strip(),
                                request.args.get("temp", "").strip(),
                                _int_arg("limit"), request.args.get("channel", "").strip()))


@app.get("/api/history/export")
def history_export():
    rows = history_rows(request.args.get("q", "").strip(),
                        request.args.get("status", "").strip(),
                        request.args.get("pipeline", "").strip(),
                        request.args.get("temp", "").strip(), 0, request.args.get("channel", "").strip())
    out = io.StringIO()
    fields = ["first_name", "last_name", "domain", "email", "status", "source", "found_at",
              "pipeline", "score", "tags", "notes"]
    w = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return Response(
        out.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads_export.csv"},
    )


@app.post("/api/leads/meta")
def update_meta():
    """Change a lead's stage, tags, notes or score. Only the fields sent change."""
    body = request.get_json(silent=True) or {}
    key = lead_key(body)
    if key is None:
        return jsonify({"error": "Lead not found: name and company are needed."}), 400
    conn = db()
    try:
        old = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?",
                           key).fetchone()
        cur = {"pipeline": "", "tags": "", "notes": "", "score": None, **(dict(old) if old else {})}
        if "pipeline" in body:
            pipeline = str(body.get("pipeline") or "").strip()
            if pipeline not in PIPELINE_VALUES:
                return jsonify({"error": f"Stage must be one of: {', '.join(v or 'new' for v in sorted(PIPELINE_VALUES))}"}), 400
            cur["pipeline"] = pipeline
        if "tags" in body:
            cur["tags"] = ",".join(t.strip() for t in str(body.get("tags") or "").split(",") if t.strip())[:500]
        if "notes" in body:
            cur["notes"] = str(body.get("notes") or "")[:5000]
        if "score" in body:
            raw = body.get("score")
            if raw in (None, "", "auto"):
                cur["score"] = None
            elif str(raw) in TEMP_SCORE:
                cur["score"] = TEMP_SCORE[str(raw)]
            else:
                try:
                    cur["score"] = max(0, min(100, int(raw)))
                except (TypeError, ValueError):
                    return jsonify({"error": "Score must be 0-100, hot, warm, cold or auto."}), 400
        save_meta(conn, key, cur["pipeline"], cur["tags"], cur["notes"], cur["score"])
        conn.commit()
        lead = conn.execute(
            "SELECT l.*, m.pipeline, m.tags, m.notes, m.score score_set FROM leads l LEFT JOIN lead_meta m "
            "ON l.first_name=m.first_name AND l.last_name=m.last_name AND l.domain=m.domain "
            "WHERE l.first_name=? AND l.last_name=? AND l.domain=?", key).fetchone()
    finally:
        conn.close()
    return jsonify({"ok": True, "lead": add_score(dict(lead)) if lead else None})


def save_meta(conn, key, pipeline, tags, notes, score):
    conn.execute(
        "INSERT INTO lead_meta (first_name, last_name, domain, pipeline, tags, notes, updated_at, score) "
        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(first_name, last_name, domain) DO UPDATE SET "
        "pipeline=excluded.pipeline, tags=excluded.tags, notes=excluded.notes, "
        "updated_at=excluded.updated_at, score=excluded.score",
        (*key, pipeline, tags, notes, datetime.now().isoformat(timespec="seconds"), score))


@app.post("/api/leads/delete")
def delete_leads():
    """Delete leads (and their stage, tags, notes). Body: {"leads": [{first_name, last_name, domain}]}.
    Also accepts a text/plain body so the page can send it with navigator.sendBeacon."""
    body = request.get_json(force=True, silent=True) or {}
    items = body.get("leads") if isinstance(body.get("leads"), list) else []
    keys = {k for k in (lead_key(x) for x in items[:5000] if isinstance(x, dict)) if k}
    if not keys:
        return jsonify({"error": "Choose at least one lead to delete."}), 400
    conn = db()
    try:
        deleted = 0
        for key in keys:
            deleted += conn.execute(
                "DELETE FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).rowcount
            conn.execute("DELETE FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", key)
            conn.execute("DELETE FROM lead_channels WHERE first_name=? AND last_name=? AND domain=?", key)
            conn.execute("DELETE FROM outreach_steps WHERE first_name=? AND last_name=? AND domain=?", key)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "deleted": deleted})


@app.get("/api/leads/lookup")
def lookup_lead():
    """Is this person already saved? Used while typing, so it never spends credits."""
    key = lead_key({"first_name": request.args.get("first", ""), "last_name": request.args.get("last", ""),
                    "domain": request.args.get("domain", "")})
    if key is None or "." not in key[2]:
        return jsonify({"found": False})
    conn = db()
    try:
        row = conn.execute(
            "SELECT * FROM leads WHERE lower(first_name)=lower(?) AND lower(last_name)=lower(?) AND domain=?",
            key).fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"found": False})
    return jsonify({"found": True, "lead": dict(row)})


INBOUND_EMAIL_RE = re.compile(r"^[\w.+'-]+@[\w-]+(\.[\w-]+)+$")
EMAIL_IN_TEXT_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)
CHANNELS = ("instagram", "whatsapp", "linkedin", "website")
# New -> Interested (they showed interest) -> Contacted (you emailed) -> Replied -> Closed
STAGE_ORDER = ["", "interested", "contacted", "replied", "closed"]
EMAIL_ANY_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)


def later_stage(a, b):
    return max(a or "", b or "", key=lambda s: STAGE_ORDER.index(s) if s in STAGE_ORDER else 0)
CHANNELS_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_channels (
    channel TEXT, handle TEXT, first_name TEXT, last_name TEXT, domain TEXT,
    profile_url TEXT, updated_at TEXT, PRIMARY KEY (channel, handle));
CREATE INDEX IF NOT EXISTS idx_lead_channels_lead ON lead_channels(first_name, last_name, domain);
"""


def _clip(value, n):
    return str(value or "").strip()[:n]


def _digits(value):
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def linkedin_handle(url):
    """'https://www.linkedin.com/in/Priya-S/?x=1' -> 'in/priya-s' (also company/ and sales/lead links)."""
    m = re.search(r"linkedin\.com/((?:in|company|pub|sales/lead)/[^/?#\s]+)", str(url or ""), re.I)
    return m.group(1).rstrip("/").lower() if m else ""


def profile_url(channel, handle):
    if channel == "instagram":
        return "" if handle.startswith("id:") else f"https://www.instagram.com/{handle}/"
    if channel == "whatsapp":
        return f"https://wa.me/{handle}"
    if channel == "linkedin":
        return f"https://www.linkedin.com/{handle}/"
    return ""


def channel_ids(body, email, phone):
    """Every identity this request carries: [(channel, handle, profile_url)]."""
    ids = []
    ig = _clip(body.get("instagram"), 60).lstrip("@").lower()
    if ig and re.fullmatch(r"[a-z0-9._]{1,30}", ig):
        ids.append(("instagram", ig))
    ig_id = _clip(body.get("instagram_id"), 40)
    if ig_id and ig_id.isdigit():
        ids.append(("instagram", "id:" + ig_id))
    wa = _digits(body.get("whatsapp"))
    if len(wa) >= 8:
        ids.append(("whatsapp", wa))
    li = linkedin_handle(body.get("linkedin_url"))
    if li:
        ids.append(("linkedin", li))
    if phone and len(phone.lstrip("+")) >= 8:
        ids.append(("phone", _digits(phone)))
    if email:
        ids.append(("email", email))
    return [(c, h, profile_url(c, h)) for c, h in ids]


def lead_channels(conn, keys=None):
    """{lead key: [{channel, handle, url}]} for the given keys (all when None)."""
    out = {}
    for r in conn.execute("SELECT * FROM lead_channels WHERE channel NOT IN ('email','phone') AND handle NOT LIKE 'id:%' ORDER BY channel"):
        k = (r["first_name"], r["last_name"], r["domain"])
        if keys is None or k in keys:
            out.setdefault(k, []).append({"channel": r["channel"], "handle": r["handle"], "url": r["profile_url"] or ""})
    return out


def rekey_lead(conn, old, new):
    """Move a lead (and its stage, notes and channels) to a new (first, last, domain) key.
    If a lead already sits at the new key the two are merged: the newer email wins, notes are joined."""
    if old == new:
        return
    src = conn.execute("SELECT * FROM leads WHERE first_name=? AND last_name=? AND domain=?", old).fetchone()
    dst = conn.execute("SELECT * FROM leads WHERE first_name=? AND last_name=? AND domain=?", new).fetchone()
    if src and not dst:
        conn.execute("UPDATE leads SET first_name=?, last_name=?, domain=? WHERE first_name=? AND last_name=? AND domain=?",
                     (*new, *old))
    elif src:
        conn.execute("DELETE FROM leads WHERE first_name=? AND last_name=? AND domain=?", old)
    m_old = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", old).fetchone()
    m_new = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", new).fetchone()
    if m_old:
        if m_new:
            tags = list(dict.fromkeys(t for t in f"{m_new['tags']},{m_old['tags']}".split(",") if t.strip()))
            notes = "\n".join(x for x in (m_new["notes"], m_old["notes"]) if x)[:5000]
            stage = later_stage(m_new["pipeline"], m_old["pipeline"])
            score = m_new["score"] if m_new["score"] is not None else m_old["score"]
            save_meta(conn, new, stage, ",".join(tags), notes, score)
            conn.execute("DELETE FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", old)
        else:
            conn.execute("UPDATE lead_meta SET first_name=?, last_name=?, domain=? WHERE first_name=? AND last_name=? AND domain=?",
                         (*new, *old))
    conn.execute("UPDATE lead_channels SET first_name=?, last_name=?, domain=? WHERE first_name=? AND last_name=? AND domain=?",
                 (*new, *old))
    if conn.execute("SELECT 1 FROM outreach_steps WHERE first_name=? AND last_name=? AND domain=?", new).fetchone():
        conn.execute("DELETE FROM outreach_steps WHERE first_name=? AND last_name=? AND domain=?", old)
    else:
        conn.execute("UPDATE outreach_steps SET first_name=?, last_name=?, domain=? WHERE first_name=? AND last_name=? AND domain=?",
                     (*new, *old))


def lead_snapshot(conn, key):
    """One lead as the Lead Router sees it: row + stage/notes + score + handles + a stable id."""
    r = conn.execute(
        "SELECT l.*, COALESCE(m.pipeline,'') pipeline, COALESCE(m.tags,'') tags, COALESCE(m.notes,'') notes, "
        "m.score score_set FROM leads l LEFT JOIN lead_meta m ON l.first_name=m.first_name AND "
        "l.last_name=m.last_name AND l.domain=m.domain WHERE l.first_name=? AND l.last_name=? AND l.domain=?", key).fetchone()
    if r is None:
        return None
    lead = add_score(dict(r))
    lead["channels"] = lead_channels(conn, {key}).get(key, [])
    first = lead["channels"][0] if lead["channels"] else None
    # Stays the same when a LinkedIn lead later moves to its company domain, so a sheet row is updated, not duplicated.
    lead["lead_id"] = f"{first['channel']}:{first['handle']}" if first else (lead["email"] or "|".join(key))
    return lead


def push_lead_event(event, lead, became_hot=False):
    """Tells the n8n Lead Router about a lead saved here (LinkedIn bookmark, email found). Background, best effort."""
    url = os.getenv("LEADS_HOOK_URL", "").strip()
    if not url or lead is None:
        return

    def send():
        try:
            requests.post(url, json={"event": event, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                     "lead": lead, "became_hot": became_hot,
                                     "app_url": request_root}, timeout=10)
        except requests.RequestException:
            pass
    request_root = request.host_url.rstrip("/") if request else ""
    threading.Thread(target=send, daemon=True).start()


def _from_token():
    return request.headers.get("Authorization", "").startswith("Bearer ")


@app.post("/api/leads/inbound")
def inbound_lead():
    """A person who reached out: website chat, a form, n8n, Instagram, WhatsApp or a saved LinkedIn profile.

    Body (at least one of email, phone, instagram, whatsapp, linkedin_url):
      email, phone, name, company, score (0-100), page, summary (or text), recording_url, chat_url,
      source (default "website-chat"), channel (instagram | whatsapp | linkedin | website),
      instagram (username), instagram_id, whatsapp (number), linkedin_url, headline,
      stage ("new", "contacted", "interested", ...; default "interested"; never moves a lead backwards).
    The same person is recognised again by any of these, so a later email or phone joins the same lead.
    No LeadOcean / Apollo credits are spent; an email is checked with Reoon when a key is set.
    """
    body = request.get_json(silent=True) or {}
    text = _clip(body.get("summary") or body.get("text") or body.get("message"), 1000)
    email = _clip(body.get("email"), 254).lower()
    if email and not INBOUND_EMAIL_RE.match(email):
        return jsonify({"error": "The email address is not valid."}), 400
    if not email and text:  # someone typed their email in a DM
        m = EMAIL_IN_TEXT_RE.search(text)
        email = m.group(0).lower() if m and INBOUND_EMAIL_RE.match(m.group(0)) else ""
    phone = "".join(ch for ch in _clip(body.get("phone"), 32) if ch.isdigit() or ch == "+")
    channel = _clip(body.get("channel"), 20).lower()
    if channel not in CHANNELS:
        channel = "website"
    ids = channel_ids(body, email, phone)
    if not ids:
        if phone:
            return jsonify({"error": "The phone number is too short."}), 400
        return jsonify({"error": "An email, phone, Instagram, WhatsApp or LinkedIn contact is needed."}), 400
    source = _clip(body.get("source"), 40) or ("website-chat" if channel == "website" else channel)
    stage_in = _clip(body.get("stage"), 20).lower()
    stage_in = "" if stage_in == "new" else stage_in if stage_in in PIPELINE_VALUES - {""} else "interested"
    name = " ".join(_clip(body.get("name"), 120).split())
    now = datetime.now().isoformat(timespec="seconds")

    conn = db()
    try:
        # 1. Someone we already know by any of their handles, or by email?
        key = None
        for ch, handle, _url in ids:
            r = conn.execute("SELECT first_name, last_name, domain FROM lead_channels WHERE channel=? AND handle=?",
                             (ch, handle)).fetchone()
            if r and conn.execute("SELECT 1 FROM leads WHERE first_name=? AND last_name=? AND domain=?", tuple(r)).fetchone():
                key = tuple(r)
                break
        if key is None and email:
            r = conn.execute("SELECT first_name, last_name, domain FROM leads WHERE email=? LIMIT 1", (email,)).fetchone()
            key = tuple(r) if r else None
        # 2. A new lead: keyed by email domain, else by the channel handle (so two "Priya"s never collide).
        if key is None:
            primary = next((i for i in ids if i[0] in ("instagram", "whatsapp", "linkedin")), None)
            if email:
                local, domain = email.split("@", 1)
            elif primary:
                local, domain = primary[1].split("/")[-1].removeprefix("id:"), f"{primary[0]}:{primary[1]}"
            else:
                local, domain = phone, "phone:" + _digits(phone)
            first, _, last = name.partition(" ") if name else (local, "", "")
            key = (first, last, domain)
        existing = conn.execute("SELECT * FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).fetchone()
        created = existing is None
        was_hot = bool(existing) and lead_snapshot(conn, key)["temp"] == "hot"

        # 3. Email and status
        old_email = (existing["email"] if existing else "") or ""
        if email and email == old_email and existing["status"] in ("valid", "risky"):
            status = existing["status"]
        elif email:
            st = lp.verify(email)
            status = "valid" if st in lp.VALID else "risky" if st in lp.RISKY or st == "unknown" else "invalid"
        elif existing and old_email:
            email, status = old_email, existing["status"]
        else:
            status = "phone" if (phone or any(c == "whatsapp" for c, _h, _u in ids)) else "social"
        if existing:
            conn.execute("UPDATE leads SET email=?, status=? WHERE first_name=? AND last_name=? AND domain=?",
                         (email or None, status, *key))
        else:
            conn.execute("INSERT INTO leads VALUES (?,?,?,?,?,?,?)", (*key, email or None, status, source, now))
        for ch, handle, url in ids:
            conn.execute("INSERT OR REPLACE INTO lead_channels VALUES (?,?,?,?,?,?,?)", (ch, handle, *key, url, now))

        # 4. Stage, tags, notes, score
        meta = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", key).fetchone()
        tags = [t.strip() for t in ((meta["tags"] if meta else "") or "").split(",") if t.strip()]
        for t in ("inbound", source, channel if channel != "website" else ""):
            if t and t not in tags:
                tags.append(t)
        try:
            score = max(0, min(100, int(body.get("score", 0))))
        except (TypeError, ValueError):
            score = 0
        line = [f"[{datetime.now():%Y-%m-%d %H:%M}] {source}" + (f" · score {score}" if "score" in body else "")]
        handles = {c: h for c, h, _u in ids}
        for label, val in (("instagram", "@" + handles["instagram"] if "instagram" in handles and not handles["instagram"].startswith("id:") else ""),
                           ("whatsapp", "+" + handles["whatsapp"] if "whatsapp" in handles else ""),
                           ("phone", phone), ("linkedin", profile_url("linkedin", handles["linkedin"]) if "linkedin" in handles else ""),
                           ("headline", _clip(body.get("headline"), 200)), ("company", _clip(body.get("company"), 120)),
                           ("page", _clip(body.get("page"), 300)), ("message" if channel in ("instagram", "whatsapp") else "summary", text),
                           ("recording", _clip(body.get("recording_url"), 300)), ("chat", _clip(body.get("chat_url"), 300))):
            if val:
                line.append(f"{label}: {val}")
        old_notes = (meta["notes"] if meta else "") or ""
        notes = (" | ".join(line) + ("\n" + old_notes if old_notes else ""))[:5000]
        old_stage = (meta["pipeline"] if meta else "") or ""
        pipeline = later_stage(old_stage, stage_in)
        old_score = meta["score"] if meta else None
        save_meta(conn, key, pipeline, ",".join(tags), notes, score if "score" in body else old_score)
        conn.commit()
        snap = lead_snapshot(conn, key)
    finally:
        conn.close()
    became_hot = snap["temp"] == "hot" and not was_hot
    if not _from_token():  # saved in this app (LinkedIn bookmark); token calls come from the router itself
        push_lead_event("lead.inbound", snap, became_hot)

    if created:
        who = name or email or phone or next((h for _c, h, _u in ids), "")
        notify.alert("inbound", f"inbound-{key[2]}-{key[0]}-{key[1]}",
                     f"LeadFinder: new {channel if channel != 'website' else 'website'} lead ({who})", line)
    return jsonify({"ok": True, "created": created, "lead": {
        "first_name": key[0], "last_name": key[1], "domain": key[2], "email": email or None,
        "phone": phone or None, "status": status, "pipeline": pipeline, "tags": ",".join(tags),
        "channels": [{"channel": c, "handle": h, "url": u} for c, h, u in ids
                     if c not in ("email", "phone") and not h.startswith("id:")],
        "score": snap["score"], "temp": snap["temp"], "lead_id": snap["lead_id"]},
        "became_hot": became_hot, "app_url": request.host_url.rstrip("/")})


@app.post("/api/leads/contacted")
def mark_contacted():
    """An email went out to these addresses (sent from Zealmail, through the n8n Lead Router).
    Body: {"to": "a@x.com, \"Ravi\" <r@y.in>"} or {"emails": [...]}, optional "subject", "message_id".
    Every saved lead with one of these emails moves to Contacted (never backwards: Replied / Closed stay)
    and gets a note. Addresses that are not leads are ignored. Answers with the updated leads."""
    body = request.get_json(silent=True) or {}
    raw = body.get("emails") if isinstance(body.get("emails"), list) else [body.get("to") or ""]
    emails = list(dict.fromkeys(m.group(0).lower() for item in raw[:50] for m in EMAIL_ANY_RE.finditer(str(item))))
    if not emails:
        return jsonify({"error": "No email address given."}), 400
    subject = _clip(body.get("subject"), 200)
    line = f"[{datetime.now():%Y-%m-%d %H:%M}] emailed" + (f": {subject}" if subject else "")
    leads = []
    conn = db()
    try:
        keys = []
        for em in emails:
            keys += [tuple(r) for r in conn.execute(
                "SELECT first_name, last_name, domain FROM leads WHERE lower(email)=?", (em,))]
            keys += [(r["first_name"], r["last_name"], r["domain"]) for r in conn.execute(
                "SELECT first_name, last_name, domain FROM lead_channels WHERE channel='email' AND handle=?", (em,))]
        for key in dict.fromkeys(keys):
            if not conn.execute("SELECT 1 FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).fetchone():
                continue
            m = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", key).fetchone()
            notes = (line + ("\n" + m["notes"] if m and m["notes"] else ""))[:5000]
            tags = [t for t in ((m["tags"] if m else "") or "").split(",") if t]
            if "emailed" not in tags:
                tags.append("emailed")
            save_meta(conn, key, later_stage(m["pipeline"] if m else "", "contacted"), ",".join(tags), notes,
                      m["score"] if m else None)
            leads.append(key)
        conn.commit()
        snaps = [lead_snapshot(conn, k) for k in leads]
    finally:
        conn.close()
    return jsonify({"ok": True, "matched": len(snaps), "leads": snaps, "app_url": request.host_url.rstrip("/")})


@app.post("/api/leads/find-email")
def find_email_for_lead():
    """Find the work email of a saved lead through its LinkedIn profile (spends source credits).
    The lead keeps its stage, notes and handles; it moves to the person's company domain."""
    key = lead_key(request.get_json(silent=True) or {})
    if key is None:
        return jsonify({"error": "Lead not found: name and company are needed."}), 400
    if not any(os.getenv(env) for env in linkedin.LOOKUP_KEYS):
        return jsonify({"error": "Finding an email from LinkedIn needs a LeadOcean, Apollo or Prospeo key."}), 400
    conn = db()
    try:
        lead = conn.execute("SELECT * FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).fetchone()
        if lead is None:
            return jsonify({"error": "Lead not found."}), 404
        li = conn.execute("SELECT handle FROM lead_channels WHERE channel='linkedin' AND first_name=? AND last_name=? AND domain=?",
                          key).fetchone()
        if li is None:
            return jsonify({"error": "This lead has no LinkedIn profile saved."}), 400
        person, status, source, logs = linkedin.find_by_linkedin(conn, profile_url("linkedin", li["handle"]))
        if person is None:
            conn.commit()
            return jsonify({"email": None, "status": "not_found", "log": "\n".join(logs), "lead": dict(key=list(key))})
        new_domain = clean_domain(person.get("domain") or "") or person["email"].split("@", 1)[1]
        new_key = ((person.get("first_name") or key[0]).strip(), (person.get("last_name") or key[1]).strip(), new_domain)
        rekey_lead(conn, key, new_key)
        conn.execute("UPDATE leads SET email=?, status=?, source=? WHERE first_name=? AND last_name=? AND domain=?",
                     (person["email"], status, source, *new_key))
        conn.execute("INSERT OR REPLACE INTO lead_channels VALUES (?,?,?,?,?,?,?)",
                     ("email", person["email"], *new_key, "", datetime.now().isoformat(timespec="seconds")))
        conn.commit()
        snap = lead_snapshot(conn, new_key)
    finally:
        conn.close()
    if not _from_token():
        push_lead_event("lead.updated", snap)
    return jsonify({"email": person["email"], "status": status, "source": source, "log": "\n".join(logs),
                    "first_name": new_key[0], "last_name": new_key[1], "domain": new_key[2]})


@app.post("/api/reverify")
def reverify_one():
    key = lead_key(request.get_json(silent=True) or {})
    if key is None:
        return jsonify({"error": "Lead not found: name and company are needed."}), 400
    first, last, domain = key
    if not os.getenv("REOON_API_KEY"):
        return jsonify({"error": "Add your Reoon key first (API keys page)."}), 400
    conn = db()
    try:
        email, status, source, log = reverify_row(
            conn, {"first_name": first, "last_name": last, "domain": domain})
    finally:
        conn.close()
    return jsonify({"email": email, "status": status, "source": source, "log": log})


@app.post("/api/reverify-bulk")
def reverify_bulk():
    body = request.get_json(silent=True) or {}
    status = str(body.get("status", "risky")).strip()
    rows = [r for r in history_rows("", status) if r["email"]]
    if not rows:
        return jsonify({"error": f"No leads with status '{status}' to re-check."}), 400
    if not os.getenv("REOON_API_KEY"):
        return jsonify({"error": "Add your Reoon key first (API keys page)."}), 400
    job_rows = [{"first_name": r["first_name"], "last_name": r["last_name"],
                 "domain": r["domain"], "email_in": r["email"]} for r in rows]
    job_id = jobs.create_job("reverify", job_rows, f"reverify-{status}")
    jobs.ensure_worker(job_process, pause_check, on_job_done)
    return jsonify({"job_id": job_id, "total": len(rows)})


# ------------------------------------------------------------------ push / outreach
@app.post("/api/push")
def push_valid():
    if not os.getenv("WEBHOOK_URL", "").strip():
        return jsonify({"error": "Set a webhook URL first (API keys page → Advanced)."}), 400
    rows = [r for r in history_rows("", "valid") if r["email"]]
    pushed = failed = 0
    for r in rows:
        ok, _ = push_webhook(lead_payload(r["first_name"], r["last_name"], r["domain"],
                                          r["email"], r["source"]), force=True)
        pushed += ok
        failed += not ok
    return jsonify({"pushed": pushed, "failed": failed, "total": len(rows)})


@app.post("/api/webhook/test")
def webhook_test():
    ok, info = push_webhook({"event": "webhook.test", "first_name": "Test", "last_name": "Lead",
                             "domain": "example.com", "email": "test@example.com", "source": "test",
                             "found_at": datetime.now().isoformat(timespec="seconds")}, force=True)
    return jsonify({"ok": ok, "info": info, **({} if ok else {"error": info})}), (200 if ok else 400)


@app.post("/api/outreach/push")
def outreach_push():
    rows = [r for r in history_rows("", "valid") if r["email"]]
    ok, info = outreach.push_leads(rows)
    return jsonify({"ok": ok, "info": info, "total": len(rows), **({} if ok else {"error": info})}), (200 if ok else 400)


# ------------------------------------------------------------------ schedules API
@app.get("/api/schedules")
def list_schedules():
    conn = db()
    try:
        return jsonify([dict(r) for r in conn.execute("SELECT * FROM schedules ORDER BY rowid")])
    finally:
        conn.close()


@app.post("/api/schedules")
def create_schedule():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip() or "schedule"
    csv_url = str(body.get("csv_url", "")).strip()
    if not csv_url.startswith(("http://", "https://")):
        return jsonify({"error": "The CSV link must start with https:// (a Google Sheet published-to-web CSV link works)."}), 400
    try:
        interval = max(1.0, float(body.get("interval_hours", 24)))
    except (TypeError, ValueError):
        return jsonify({"error": "Run every (hours) must be a number."}), 400
    sid = secrets.token_hex(6)
    conn = db()
    try:
        conn.execute("INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?)",
                     (sid, name, csv_url, interval, str(body.get("sheet_id", "")).strip(),
                      1 if body.get("enabled", True) else 0, None, None))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"id": sid})


@app.post("/api/schedules/<sid>")
def update_schedule(sid):
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        s = conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if s is None:
            return jsonify({"error": "Schedule not found."}), 404
        enabled = 1 if body.get("enabled", s["enabled"]) else 0
        interval = s["interval_hours"]
        if "interval_hours" in body:
            try:
                interval = max(1.0, float(body["interval_hours"]))
            except (TypeError, ValueError):
                return jsonify({"error": "Run every (hours) must be a number."}), 400
        conn.execute("UPDATE schedules SET enabled=?, interval_hours=?, sheet_id=? WHERE id=?",
                     (enabled, interval, str(body.get("sheet_id", s["sheet_id"])).strip(), sid))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.delete("/api/schedules/<sid>")
def delete_schedule(sid):
    conn = db()
    try:
        conn.execute("DELETE FROM schedules WHERE id=?", (sid,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.post("/api/schedules/<sid>/run")
def run_schedule_now(sid):
    err = keys_ready()
    if err:
        return jsonify({"error": err}), 400
    job_id, error = run_schedule(sid)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"job_id": job_id})


# ------------------------------------------------------------------ dashboard
@app.get("/api/quota")
def quota():
    conn = db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT provider, used, monthly_limit, resets_on FROM quotas")]
        for r in rows:
            pause = lp.paused_until(conn, r["provider"])
            r["paused_until"] = pause[0].isoformat() if pause else None
            r["paused_reason"] = pause[1] if pause else ""
    finally:
        conn.close()
    order = lp.provider_order()
    rows.sort(key=lambda r: order.index(r["provider"]) if r["provider"] in order else 99)
    for r in rows:
        r["remaining"] = max(0, r["monthly_limit"] - r["used"])
        r["configured"] = bool(os.getenv(f"{r['provider'].upper()}_API_KEY"))
        r["exhausted"] = r["remaining"] <= 0 or bool(r["paused_until"])
        r["low"] = r["remaining"] <= max(2, r["monthly_limit"] // 10)
    return jsonify(rows)


@app.get("/api/leadocean/account")
def leadocean_account():
    """LeadOcean ka asli plan/usage (free endpoint) — local counter se compare karo."""
    if not os.getenv("LEADOCEAN_API_KEY"):
        return jsonify({"error": "Add your LeadOcean key first."}), 400
    try:
        r = requests.get(lp.LEADOCEAN_BASE + "/v1/account",
                         headers={"x-api-key": os.environ["LEADOCEAN_API_KEY"]}, timeout=15)
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        return jsonify({"error": f"Could not reach LeadOcean: {exc}"}), 502
    if not r.ok or body.get("success") is False:
        msg = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error")
        return jsonify({"error": f"LeadOcean: HTTP {r.status_code} {msg or ''}".strip()}), 502
    return jsonify({"account": body.get("data", body),
                    "quota_state": r.headers.get("X-Quota-State", ""),
                    "quota_reset": r.headers.get("X-Quota-Reset", "")})


@app.post("/api/notify/test")
def notify_test():
    to = notify.recipients() or ([session["email"]] if session.get("email") else [])
    if not to:
        return jsonify({"error": "Set an alert email address first."}), 400
    ok, info = notify.send_email(to, "LeadFinder test alert",
                                 "Resend is connected. Alerts will arrive at this address.",
                                 notify._wrap("Test alert", ["Resend is connected.",
                                                             "Alerts will arrive at this address."]))
    return jsonify({"ok": ok, "info": info, **({} if ok else {"error": info})}), (200 if ok else 400)


@app.get("/api/stats")
def stats():
    conn = db()
    try:
        status_counts = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) c FROM leads GROUP BY status")}
        pipeline_counts = {r["pipeline"]: r["c"] for r in conn.execute(
            "SELECT COALESCE(m.pipeline,'') pipeline, COUNT(*) c FROM leads l LEFT JOIN lead_meta m "
            "ON l.first_name=m.first_name AND l.last_name=m.last_name AND l.domain=m.domain "
            "GROUP BY COALESCE(m.pipeline,'')")}
        daily = [dict(r) for r in conn.execute(
            "SELECT substr(found_at,1,10) found_at, status, COUNT(*) c FROM leads GROUP BY substr(found_at,1,10), status "
            "ORDER BY substr(found_at,1,10) DESC LIMIT 270")]
    finally:
        conn.close()
    temps = {"hot": 0, "warm": 0, "cold": 0}
    for r in history_rows("", ""):
        temps[r["temp"]] += 1
    return jsonify({"status_counts": status_counts, "pipeline_counts": pipeline_counts,
                    "temp_counts": temps, "daily": daily})


# ------------------------------------------------------------------ Outreach today (daily Instagram routine)
# Day 1 warm up (follow, like, comment) -> next day DM -> 3 days later one follow-up -> 4 more days: stop.
OUTREACH_STEPS = {"followed": "followed_at", "dm": "dm_at", "followup": "followup_at", "replied": "replied_at", "stop": "stopped_at"}
OUTREACH_DEFAULTS = {
    "dm1": "Hi [naam]! \U0001F60A Aapka [post] dekha, finish bahut clean hai.\n\nEk chhota sa sawaal tha: rush mein DMs ka reply "
           "aap khud karti ho, ya koi help karta hai? Hum Zealcoder se hain, home bakers ke liye Instagram auto-reply set "
           "karte hain, isliye pooch rahe hain.",
    "followup": "Hi [naam], ek kaam ki cheez bhej rahe hain \U0001F60A\n\nJab orders full ho jaayein, to DMs mein ye reply laga "
                "sakti ho:\n\"Thank you! \U0001F64F Aaj ki bookings full hain. [date] se orders khule hain, menu ye raha: [link].\"\n\n"
                "Agar kabhi chahiye ki ye apne aap jaaye, bata dena. Zealcoder",
}
FOLLOWUP_AFTER_DAYS, STOP_AFTER_DAYS = 3, 4


def _outreach_cap():
    try:
        return max(1, min(100, int(os.getenv("OUTREACH_DAILY", "20"))))
    except ValueError:
        return 20


def _outreach_templates(conn):
    out = dict(OUTREACH_DEFAULTS)
    for k, v in conn.execute("SELECT k, v FROM app_kv WHERE k IN ('outreach_dm1','outreach_followup')"):
        out[k.removeprefix("outreach_")] = v
    return out


def _followers_from_notes(notes):
    m = re.search(r"followers: (\d+)", notes or "")
    return int(m.group(1)) if m else None


@app.get("/api/outreach/today")
def outreach_today():
    """Today's Instagram outreach list. ?tag=home-baker limits it to leads with that tag (default: all).
    Returns warmup (follow + engage today), dm (followed on an earlier day), followup (DM 3+ days ago, no reply),
    stop (follow-up 4+ days ago, no reply), replied, and counts for today and the last 7 days."""
    tag = re.sub(r"[^a-z0-9-]", "", str(request.args.get("tag", "")).lower())[:40]
    now = datetime.now()
    today = now.date().isoformat()
    conn = db()
    try:
        rows = conn.execute(
            "SELECT l.first_name, l.last_name, l.domain, l.found_at, c.handle, c.profile_url, "
            "COALESCE(m.pipeline,'') pipeline, COALESCE(m.tags,'') tags, COALESCE(m.notes,'') notes, "
            "o.followed_at, o.dm_at, o.followup_at, o.replied_at, o.stopped_at "
            "FROM leads l JOIN lead_channels c ON c.channel='instagram' AND c.first_name=l.first_name "
            "AND c.last_name=l.last_name AND c.domain=l.domain "
            "LEFT JOIN lead_meta m ON m.first_name=l.first_name AND m.last_name=l.last_name AND m.domain=l.domain "
            "LEFT JOIN outreach_steps o ON o.first_name=l.first_name AND o.last_name=l.last_name AND o.domain=l.domain "
            "ORDER BY l.found_at").fetchall()
        tpl = _outreach_templates(conn)
    finally:
        conn.close()
    seen, out = set(), {"warmup": [], "dm": [], "followup": [], "stop": [], "replied": []}
    day = lambda ts: (ts or "")[:10]
    age = lambda ts: (now - datetime.fromisoformat(ts)).days if ts else None
    week_ago = (now - timedelta(days=7)).isoformat(timespec="seconds")
    stats = {"followed_today": 0, "dm_today": 0, "followup_today": 0, "replied_today": 0,
             "dm_7d": 0, "replied_7d": 0, "waiting_tomorrow": 0, "pool": 0}
    for r in rows:
        key = (r["first_name"], r["last_name"], r["domain"])
        if key in seen:  # a lead with two Instagram handles shows once
            continue
        seen.add(key)
        tags = [t.strip() for t in r["tags"].split(",") if t.strip()]
        if tag and tag not in tags:
            continue
        stats["followed_today"] += day(r["followed_at"]) == today
        stats["dm_today"] += day(r["dm_at"]) == today
        stats["followup_today"] += day(r["followup_at"]) == today
        stats["replied_today"] += day(r["replied_at"]) == today
        stats["dm_7d"] += bool(r["dm_at"] and r["dm_at"] >= week_ago)
        stats["replied_7d"] += bool(r["replied_at"] and r["replied_at"] >= week_ago)
        item = {"first_name": key[0], "last_name": key[1], "domain": key[2], "name": " ".join(x for x in key[:2] if x),
                "handle": r["handle"], "url": r["profile_url"] or f"https://www.instagram.com/{r['handle']}/",
                "dm_url": f"https://ig.me/m/{r['handle']}", "stage": r["pipeline"],
                "followers": _followers_from_notes(r["notes"]), "followed_at": r["followed_at"], "dm_at": r["dm_at"],
                "followup_at": r["followup_at"], "replied_at": r["replied_at"]}
        if r["stopped_at"] or r["pipeline"] == "closed":
            continue
        if r["pipeline"] == "interested":  # demo agreed: lives in My leads from here
            continue
        if r["replied_at"] or r["pipeline"] == "replied":
            out["replied"].append(item)
            continue
        if r["followup_at"]:
            if age(r["followup_at"]) >= STOP_AFTER_DAYS:
                out["stop"].append(item)
        elif r["dm_at"]:
            if age(r["dm_at"]) >= FOLLOWUP_AFTER_DAYS:
                out["followup"].append(item)
        elif r["followed_at"]:
            if day(r["followed_at"]) < today:
                out["dm"].append(item)
            else:
                stats["waiting_tomorrow"] += 1
        else:
            stats["pool"] += 1
            out["warmup"].append(item)
    cap = _outreach_cap()
    out["warmup"] = out["warmup"][:max(0, cap - stats["followed_today"])]
    out["replied"].sort(key=lambda x: x["replied_at"] or "", reverse=True)
    return jsonify({**out, "stats": stats, "cap": cap, "templates": tpl, "today": today,
                    "followup_after_days": FOLLOWUP_AFTER_DAYS, "stop_after_days": STOP_AFTER_DAYS})


@app.post("/api/outreach/mark")
def outreach_mark():
    """Tick a step for one lead: {"lead": {first_name, last_name, domain}, "step": followed|dm|followup|replied|stop|interested,
    "undo": false}. DM sent -> stage Contacted, replied -> Replied, interested -> Interested, stop -> Closed (no reply)."""
    body = request.get_json(silent=True) or {}
    key = lead_key(body.get("lead") or {})
    step = str(body.get("step", ""))
    if not key or step not in (*OUTREACH_STEPS, "interested"):
        return jsonify({"error": "Unknown lead or step."}), 400
    undo = bool(body.get("undo"))
    now = datetime.now().isoformat(timespec="seconds")
    conn = db()
    try:
        if not conn.execute("SELECT 1 FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).fetchone():
            return jsonify({"error": "That lead isn't in My leads any more."}), 404
        conn.execute("INSERT OR IGNORE INTO outreach_steps (first_name, last_name, domain) VALUES (?,?,?)", key)
        if step in OUTREACH_STEPS:
            col = OUTREACH_STEPS[step]
            conn.execute(f"UPDATE outreach_steps SET {col}=? WHERE first_name=? AND last_name=? AND domain=?",
                         (None if undo else now, *key))
        m = conn.execute("SELECT * FROM lead_meta WHERE first_name=? AND last_name=? AND domain=?", key).fetchone()
        stage, tags, notes, score = (m["pipeline"] or "", m["tags"] or "", m["notes"] or "", m["score"]) if m else ("", "", "", None)
        new_stage = stage
        if not undo:
            if step == "dm" and stage == "":
                new_stage = "contacted"
            elif step == "replied" and stage in ("", "contacted"):
                new_stage = "replied"
            elif step == "interested":
                new_stage = "interested"
            elif step == "stop":
                new_stage = "closed"
                notes = (notes + ("\n" if notes else "") + f"[{datetime.now():%Y-%m-%d %H:%M}] Outreach stopped: no reply")[-5000:]
        elif step == "dm" and stage == "contacted":
            new_stage = ""
        elif step == "stop" and stage == "closed":
            new_stage = ""
        if new_stage != stage or step == "stop":
            save_meta(conn, key, new_stage, tags, notes, score)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "stage": new_stage})


@app.post("/api/outreach/templates")
def outreach_templates():
    """Save the DM texts shown on the Outreach page: {"dm1": "...", "followup": "..."}. [naam] becomes the lead's name."""
    body = request.get_json(silent=True) or {}
    conn = db()
    try:
        for k in ("dm1", "followup"):
            if k in body:
                v = str(body.get(k) or "").strip()[:2000]
                if v:
                    conn.execute("INSERT INTO app_kv VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (f"outreach_{k}", v))
                else:
                    conn.execute("DELETE FROM app_kv WHERE k=?", (f"outreach_{k}",))
        conn.commit()
        return jsonify({"ok": True, "templates": _outreach_templates(conn)})
    finally:
        conn.close()


# ------------------------------------------------------------------ Instagram accounts (Business Discovery)
def _ig_saved(conn, handles):
    if not handles:
        return set()
    marks = ",".join("?" * len(handles))
    return {r[0] for r in conn.execute(
        f"SELECT c.handle FROM lead_channels c JOIN leads l ON l.first_name=c.first_name AND "
        f"l.last_name=c.last_name AND l.domain=c.domain WHERE c.channel='instagram' AND c.handle IN ({marks})", handles)}


@app.get("/api/ig/status")
def ig_status():
    return jsonify({"configured": instagram.configured()})


@app.post("/api/ig/lookup")
def ig_lookup():
    """Body: {"text": "handles or profile links, any separator"}. Up to 30 handles a call.
    Returns {"profiles": [...], "invalid": [...]} with followers, posts, bio, last post when Instagram has them."""
    body = request.get_json(silent=True) or {}
    handles, bad = instagram.parse_handles(_clip(body.get("text"), 20000))
    if not handles:
        return jsonify({"error": "Paste at least one Instagram handle or profile link."}), 400
    if len(handles) > 30:
        return jsonify({"error": f"That's {len(handles)} accounts. Look up 30 or fewer at a time."}), 400
    out = []
    for h in handles:
        try:
            out.append(instagram.lookup(h))
        except instagram.IGError as e:
            if not out:
                return jsonify({"error": str(e)}), 502
            out += [instagram.basic(x, str(e)) for x in handles[len(out):]]
            break
    conn = db()
    try:
        saved = _ig_saved(conn, [p["handle"] for p in out])
    finally:
        conn.close()
    for p in out:
        p["saved"] = p["handle"] in saved
    return jsonify({"profiles": out, "invalid": bad, "configured": instagram.configured()})


def _ig_note(p):
    bits = [f"[{datetime.now():%Y-%m-%d %H:%M}] Instagram @{p['handle']}"]
    num = lambda v: v if isinstance(v, int) and v >= 0 else None
    if num(p.get("followers")) is not None:
        bits.append(f"followers: {p['followers']}")
    if num(p.get("posts")) is not None:
        bits.append(f"posts: {p['posts']}")
    if num(p.get("last_post_days")) is not None:
        bits.append(f"last post: {p['last_post_days']} days ago")
    if num(p.get("avg_likes")) is not None:
        bits.append(f"avg likes: {p['avg_likes']}")
    for label in ("website", "bio"):
        v = " ".join(_clip(p.get(label), 300).split())
        if v:
            bits.append(f"{label}: {v}")
    return " | ".join(bits)


@app.post("/api/ig/save")
def ig_save():
    """Save looked-up accounts as leads: {"profiles": [...from /api/ig/lookup], "tag": "home-baker"}.
    Lead key matches what the Instagram DM inbound uses (domain instagram:<handle>), so a later DM from
    the same account lands on the same lead. Accounts already saved are skipped."""
    body = request.get_json(silent=True) or {}
    items = body.get("profiles") or []
    if not isinstance(items, list) or not items:
        return jsonify({"error": "Pick at least one account."}), 400
    tag = re.sub(r"[^a-z0-9 -]", "", _clip(body.get("tag"), 40).lower()).strip().replace(" ", "-")
    now = datetime.now().isoformat(timespec="seconds")
    created, skipped = 0, 0
    conn = db()
    try:
        for p in items[:100]:
            if not isinstance(p, dict):
                continue
            handles, _ = instagram.parse_handles(p.get("handle"))
            if not handles:
                continue
            h = handles[0]
            if _ig_saved(conn, [h]):
                skipped += 1
                continue
            name = " ".join(_clip(p.get("name"), 120).split()) or h
            key = (name, "", f"instagram:{h}")
            conn.execute("INSERT OR REPLACE INTO leads VALUES (?,?,?,?,?,?,?)", (*key, None, "social", "instagram", now))
            conn.execute("INSERT OR REPLACE INTO lead_channels VALUES (?,?,?,?,?,?,?)",
                         ("instagram", h, *key, profile_url("instagram", h), now))
            save_meta(conn, key, "", ",".join(t for t in ("instagram", tag) if t), _ig_note({**p, "handle": h}), None)
            created += 1
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "created": created, "skipped": skipped})


# ------------------------------------------------------------------ Google Maps (Places API)
def _places_saved(conn, ids):
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    return {r[0] for r in conn.execute(
        f"SELECT c.handle FROM lead_channels c JOIN leads l ON l.first_name=c.first_name AND "
        f"l.last_name=c.last_name AND l.domain=c.domain WHERE c.channel='gmaps' AND c.handle IN ({marks})", ids)}


@app.post("/api/places/search")
def places_search():
    """Search Google Maps for local businesses: {"query": "dental clinic in Jalandhar", "page_token": ""}.
    One call = up to 20 places, counted against PLACES_LIMIT for the month."""
    body = request.get_json(silent=True) or {}
    query = " ".join(_clip(body.get("query"), 200).split())
    token = _clip(body.get("page_token"), 2000)
    if len(query) < 3:
        return jsonify({"error": "Type what to search, e.g. dental clinic in Jalandhar."}), 400
    if not places.key():
        return jsonify({"error": "Add your Google Places API key in Settings first."}), 400
    conn = db()
    try:
        n, cap = places.used(conn), places.limit()
        if n >= cap:
            return jsonify({"error": f"This month's Google Maps limit ({cap} searches) is used up. "
                                     "Raise it in Settings if you are fine paying Google for more."}), 429
        try:
            found, next_token = places.search(query, token)
        except places.PlacesError as e:
            return jsonify({"error": str(e)}), 502
        places.count_call(conn)
        saved = _places_saved(conn, [p["id"] for p in found if p["id"]])
        for p in found:
            p["saved"] = p["id"] in saved
        return jsonify({"places": found, "next_page_token": next_token, "used": n + 1, "limit": cap})
    finally:
        conn.close()


@app.get("/api/places/usage")
def places_usage():
    conn = db()
    try:
        return jsonify({"used": places.used(conn), "limit": places.limit(), "key_set": bool(places.key())})
    finally:
        conn.close()


@app.post("/api/places/save")
def places_save():
    """Save businesses picked from a Google Maps search as leads (stage New, tag gmaps + optional tag).
    Body: {"places": [{id, name, address, phone, whatsapp, website, domain, instagram, rating, reviews,
    maps_url, category}], "tag": "dental"}. A place already saved is skipped."""
    body = request.get_json(silent=True) or {}
    items = body.get("places") or []
    if not isinstance(items, list) or not items:
        return jsonify({"error": "Pick at least one business."}), 400
    tag = re.sub(r"[^a-z0-9 -]", "", _clip(body.get("tag"), 40).lower()).strip().replace(" ", "-")
    now = datetime.now().isoformat(timespec="seconds")
    created, skipped, out = 0, 0, []
    conn = db()
    try:
        for p in items[:200]:
            if not isinstance(p, dict):
                continue
            pid = _clip(p.get("id"), 300)
            name = " ".join(_clip(p.get("name"), 120).split())
            if not pid or not name or not re.fullmatch(r"[A-Za-z0-9_-]+", pid):
                continue
            if _places_saved(conn, [pid]):
                skipped += 1
                continue
            domain = places.domain_of(p.get("website")) or f"gmaps:{pid}"
            key = (name, "", domain)
            if conn.execute("SELECT 1 FROM leads WHERE first_name=? AND last_name=? AND domain=?", key).fetchone():
                key = (name, "", f"gmaps:{pid}")  # same name on the same site (a chain branch): keep both
            phone = "".join(ch for ch in _clip(p.get("phone"), 32) if ch.isdigit() or ch == "+")
            wa = places.mobile_in(phone)
            ig = _clip(p.get("instagram"), 30).lower()
            maps_url = _clip(p.get("maps_url"), 300)
            if not maps_url.startswith("https://"):
                maps_url = ""
            status = "phone" if phone else "social"
            conn.execute("INSERT OR REPLACE INTO leads VALUES (?,?,?,?,?,?,?)", (*key, None, status, "gmaps", now))
            chans = [("gmaps", pid, maps_url)]
            if wa:
                chans.append(("whatsapp", wa, profile_url("whatsapp", wa)))
            if phone and len(_digits(phone)) >= 8:
                chans.append(("phone", _digits(phone), ""))
            if ig and re.fullmatch(r"[a-z0-9._]{1,30}", ig):
                chans.append(("instagram", ig, profile_url("instagram", ig)))
            for ch, handle, url in chans:
                conn.execute("INSERT OR IGNORE INTO lead_channels VALUES (?,?,?,?,?,?,?)", (ch, handle, *key, url, now))
            line = [f"[{datetime.now():%Y-%m-%d %H:%M}] Google Maps"]
            rating = p.get("rating")
            for label, val in (("category", _clip(p.get("category"), 60)), ("phone", phone),
                               ("rating", f"{rating} ({int(p.get('reviews') or 0)} reviews)" if rating else ""),
                               ("website", _clip(p.get("website"), 200)), ("address", _clip(p.get("address"), 250)),
                               ("maps", maps_url)):
                if val:
                    line.append(f"{label}: {val}")
            tags = ",".join(t for t in ("gmaps", tag) if t)
            save_meta(conn, key, "", tags, " | ".join(line), None)
            created += 1
            out.append({"id": pid, "first_name": key[0], "last_name": "", "domain": key[2]})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "created": created, "skipped": skipped, "leads": out})


@app.get("/api/sample.csv")
def sample_csv():
    return Response(
        "first_name,last_name,domain\nPatrick,Collison,stripe.com\n",
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sample_leads.csv"},
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)