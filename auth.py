"""Sign-in: Google OAuth, 6-digit email code (sent with Resend), and the old APP_PASSWORD.

Only addresses in ALLOWED_EMAILS can get in, whichever method they use:
    ALLOWED_EMAILS="you@gmail.com, @yourcompany.com"   (exact address or @domain)

Google (console.cloud.google.com -> APIs & Services -> Credentials -> OAuth client, Web):
    GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
    Authorized redirect URI: https://<your-domain>/auth/google/callback
    GOOGLE_REDIRECT_URI     optional override (else built from the request; behind a
                            reverse proxy set TRUST_PROXY=1 so it comes out https)
Email code:
    RESEND_API_KEY + RESEND_FROM set, and EMAIL_LOGIN not "0".
"""
import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

import requests
from flask import Blueprint, jsonify, redirect, request, session, url_for

import jobs
import lead_pipeline as lp
import notify

bp = Blueprint("auth", __name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
TIMEOUT = 15

CODE_TTL = 600          # 10 min
CODE_RESEND_GAP = 60    # ek email par 1 code / minute
CODE_MAX_TRIES = 5

PUBLIC_PATHS = {"/auth/google", "/auth/google/callback", "/api/auth/config",
                "/api/login/email/start", "/api/login/email/verify"}

_SCHEMA = """CREATE TABLE IF NOT EXISTS login_codes (
    email TEXT PRIMARY KEY, code_hash TEXT, expires REAL, tries INTEGER, sent_at REAL)"""
_ip_hits = {}
_ip_lock = threading.Lock()


# ------------------------------------------------------------------ config
def allowed_list():
    return [x.strip().lower() for x in os.getenv("ALLOWED_EMAILS", "").split(",") if x.strip()]


def email_allowed(email):
    email = (email or "").strip().lower()
    if "@" not in email:
        return False
    domain = "@" + email.rsplit("@", 1)[1]
    return any(a == email or a == domain for a in allowed_list())


def google_enabled():
    return bool(os.getenv("GOOGLE_CLIENT_ID", "").strip() and os.getenv("GOOGLE_CLIENT_SECRET", "").strip())


def email_login_enabled():
    return os.getenv("EMAIL_LOGIN", "1") != "0" and notify.configured() and bool(allowed_list())


def password_enabled():
    return bool(os.getenv("APP_PASSWORD"))


def auth_enabled():
    return password_enabled() or google_enabled() or email_login_enabled()


def is_authed():
    return not auth_enabled() or session.get("auth") is True


def sign_in(email, name="", picture="", method="password"):
    session.clear()  # session fixation se bachao
    session.permanent = True
    session.update({"auth": True, "email": email, "name": name, "picture": picture,
                    "method": method, "at": datetime.now().isoformat(timespec="seconds")})


def _rate_ok(key, limit=10, window=600):
    now = time.monotonic()
    with _ip_lock:
        hits = [t for t in _ip_hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _ip_hits[key] = hits
            return False
        hits.append(now)
        _ip_hits[key] = hits
    return True


def _db():
    with jobs.DB_LOCK:
        conn = lp.db()
    conn.execute(_SCHEMA)
    return conn


def _login_error(msg):
    return redirect("/login?" + urlencode({"error": msg}))


# ------------------------------------------------------------------ public info
@bp.get("/api/auth/config")
def auth_config():
    return jsonify({"google": google_enabled(), "email": email_login_enabled(),
                    "password": password_enabled(), "enabled": auth_enabled()})


@bp.get("/api/me")
def me():
    return jsonify({"auth": auth_enabled(), "email": session.get("email", ""),
                    "name": session.get("name", ""), "picture": session.get("picture", ""),
                    "method": session.get("method", "")})


# ------------------------------------------------------------------ Google OAuth
def _redirect_uri():
    return os.getenv("GOOGLE_REDIRECT_URI", "").strip() or url_for("auth.google_callback", _external=True)


@bp.get("/auth/google")
def google_start():
    if not google_enabled():
        return _login_error("Google sign-in is not set up on this server.")
    if not _rate_ok("g:" + (request.remote_addr or "?"), limit=20):
        return _login_error("Too many attempts. Try again in a few minutes.")
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    session["oauth_state"] = state
    session["oauth_verifier"] = verifier
    params = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    hint = request.args.get("login_hint", "").strip()
    if hint:
        params["login_hint"] = hint
    return redirect(GOOGLE_AUTH_URL + "?" + urlencode(params))


@bp.get("/auth/google/callback")
def google_callback():
    if not google_enabled():
        return _login_error("Google sign-in is not set up on this server.")
    expected = session.pop("oauth_state", None)
    verifier = session.pop("oauth_verifier", None)
    if request.args.get("error"):
        return _login_error("Google sign-in was cancelled.")
    state = request.args.get("state", "")
    if not expected or not verifier or not hmac.compare_digest(state, expected):
        return _login_error("Sign-in expired. Please try again.")
    code = request.args.get("code", "")
    if not code:
        return _login_error("Google did not return a sign-in code.")
    try:
        tok = requests.post(GOOGLE_TOKEN_URL, data={
            "code": code,
            "client_id": os.environ["GOOGLE_CLIENT_ID"].strip(),
            "client_secret": os.environ["GOOGLE_CLIENT_SECRET"].strip(),
            "redirect_uri": _redirect_uri(),
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }, timeout=TIMEOUT)
        if not tok.ok:
            return _login_error("Google rejected the sign-in. Check the client ID, secret and redirect URI.")
        access = tok.json().get("access_token", "")
        info = requests.get(GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {access}"},
                            timeout=TIMEOUT)
        info.raise_for_status()
        user = info.json()
    except (requests.RequestException, ValueError):
        return _login_error("Could not reach Google. Try again.")
    email = str(user.get("email", "")).lower()
    if not user.get("email_verified"):
        return _login_error("Your Google email is not verified.")
    if not allowed_list():
        return _login_error("No one is allowed yet: set ALLOWED_EMAILS on the server.")
    if not email_allowed(email):
        return _login_error(f"{email} is not allowed to use this app.")
    sign_in(email, user.get("name", ""), user.get("picture", ""), "google")
    return redirect("/")


# ------------------------------------------------------------------ email code (Resend)
def _hash_code(email, code):
    secret = (os.getenv("SECRET_KEY") or "dev").encode()
    return hmac.new(secret, f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


@bp.post("/api/login/email/start")
def email_start():
    if not email_login_enabled():
        return jsonify({"error": "Email sign-in is not set up on this server."}), 400
    body = request.get_json(silent=True) or {}
    email = str(body.get("email", "")).strip().lower()
    if "@" not in email or len(email) > 254:
        return jsonify({"error": "Enter a valid email address."}), 400
    if not _rate_ok("e:" + (request.remote_addr or "?")):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    generic = {"ok": True, "message": "If this email is allowed, a 6-digit code is on its way."}
    if not email_allowed(email):
        time.sleep(0.5)
        return jsonify(generic)  # allowlist ko leak mat karo
    conn = _db()
    try:
        row = conn.execute("SELECT sent_at FROM login_codes WHERE email=?", (email,)).fetchone()
        if row and time.time() - row["sent_at"] < CODE_RESEND_GAP:
            return jsonify({"error": "A code was just sent. Wait a minute before asking again."}), 429
        code = f"{secrets.randbelow(10**6):06d}"
        conn.execute("INSERT OR REPLACE INTO login_codes VALUES (?,?,?,?,?)",
                     (email, _hash_code(email, code), time.time() + CODE_TTL, 0, time.time()))
        conn.commit()
    finally:
        conn.close()
    ok, info = notify.send_email(
        email, f"Your LeadFinder sign-in code: {code}",
        f"Your LeadFinder sign-in code is {code}\n\nIt expires in 10 minutes. "
        "If you did not ask for it, ignore this email.",
        notify._wrap("Your sign-in code",
                     [f"Code: {code}", "It expires in 10 minutes.",
                      "If you did not ask for it, ignore this email."]),
    )
    if not ok:
        return jsonify({"error": f"Could not send the code ({info})."}), 502
    return jsonify(generic)


@bp.post("/api/login/email/verify")
def email_verify():
    if not email_login_enabled():
        return jsonify({"error": "Email sign-in is not set up on this server."}), 400
    body = request.get_json(silent=True) or {}
    email = str(body.get("email", "")).strip().lower()
    code = "".join(ch for ch in str(body.get("code", "")) if ch.isdigit())
    bad = jsonify({"error": "Wrong or expired code."}), 401
    if not _rate_ok("v:" + (request.remote_addr or "?"), limit=20):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM login_codes WHERE email=?", (email,)).fetchone()
        if row is None or time.time() > row["expires"] or row["tries"] >= CODE_MAX_TRIES:
            time.sleep(0.5)
            return bad
        if not (len(code) == 6 and hmac.compare_digest(row["code_hash"], _hash_code(email, code))):
            conn.execute("UPDATE login_codes SET tries = tries + 1 WHERE email=?", (email,))
            conn.commit()
            time.sleep(0.5)
            return bad
        conn.execute("DELETE FROM login_codes WHERE email=?", (email,))
        conn.commit()
    finally:
        conn.close()
    if not email_allowed(email):  # allowlist badal gayi ho to
        return bad
    sign_in(email, method="email")
    return jsonify({"ok": True})


def cleanup_codes():
    conn = _db()
    try:
        conn.execute("DELETE FROM login_codes WHERE expires < ?", (time.time() - 3600,))
        conn.commit()
    finally:
        conn.close()


SESSION_LIFETIME = timedelta(days=int(os.getenv("SESSION_DAYS", "30")))
