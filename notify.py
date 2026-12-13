"""Resend se transactional emails: login codes + app alerts (credits khatam, job done).

Resend ki Acceptable Use Policy cold outreach / scraped lists allow nahi karti, isliye
leads ko email yahan se NAHI jaate — woh Instantly / Smartlead / lemlist se jaate hain.

Env (ya UI se, encrypted DB mein):
    RESEND_API_KEY   re_...
    RESEND_FROM      "LeadFinder <alerts@yourdomain.com>"  (domain Resend mein verified ho)
    NOTIFY_EMAIL     alerts kis ko jaayein (comma separated)
    NOTIFY_EVENTS    "exhausted,job_done,job_paused,inbound" (default sab)
"""
import html
import os
import threading
from datetime import datetime

import requests

import lead_pipeline as lp

RESEND_URL = "https://api.resend.com/emails"
TIMEOUT = 15
ALL_EVENTS = ("exhausted", "job_done", "job_paused", "inbound")
NAMES = {"leadocean": "LeadOcean", "apollo": "Apollo", "prospeo": "Prospeo", "hunter": "Hunter"}


def configured():
    return bool(os.getenv("RESEND_API_KEY", "").strip() and os.getenv("RESEND_FROM", "").strip())


def recipients():
    return [x.strip() for x in os.getenv("NOTIFY_EMAIL", "").split(",") if x.strip()]


def event_enabled(event):
    raw = os.getenv("NOTIFY_EVENTS", ",".join(ALL_EVENTS))
    return event in {x.strip() for x in raw.split(",")}


def send_email(to, subject, text, html_body=None, idempotency_key=None):
    """-> (ok, info). to: str or list."""
    if not configured():
        return False, "Resend set nahi hai (RESEND_API_KEY + RESEND_FROM)."
    headers = {"Authorization": f"Bearer {os.environ['RESEND_API_KEY'].strip()}",
               "Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:256]
    body = {"from": os.environ["RESEND_FROM"].strip(),
            "to": to if isinstance(to, list) else [to],
            "subject": subject, "text": text}
    if html_body:
        body["html"] = html_body
    try:
        r = requests.post(RESEND_URL, headers=headers, json=body, timeout=TIMEOUT)
    except requests.RequestException as exc:
        return False, str(exc)
    if r.ok:
        return True, (r.json() or {}).get("id", "sent") if r.content else "sent"
    try:
        msg = (r.json() or {}).get("message") or r.text[:200]
    except ValueError:
        msg = r.text[:200]
    return False, f"HTTP {r.status_code}: {msg}"


def _wrap(title, lines):
    items = "".join(f"<p style='margin:0 0 8px'>{html.escape(x)}</p>" for x in lines)
    return (f"<div style='font-family:system-ui,sans-serif;font-size:14px;color:#111'>"
            f"<h2 style='font-size:16px;margin:0 0 12px'>{html.escape(title)}</h2>{items}"
            f"<p style='color:#888;font-size:12px;margin-top:16px'>LeadFinder alert</p></div>")


def _already_sent(key):
    """Same alert ek hi baar jaaye (restart ke baad bhi)."""
    conn = lp.db()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS notify_log (key TEXT PRIMARY KEY, sent_at TEXT)")
        cur = conn.execute("INSERT OR IGNORE INTO notify_log VALUES (?,?)",
                           (key, datetime.now().isoformat(timespec="seconds")))
        conn.commit()
        return cur.rowcount == 0
    finally:
        conn.close()


def alert(event, key, subject, lines):
    """Fire-and-forget alert to NOTIFY_EMAIL; never blocks or raises into the caller."""
    if not (configured() and recipients() and event_enabled(event)):
        return

    def _run():
        try:
            if _already_sent(key):
                return
            send_email(recipients(), subject, "\n".join(lines), _wrap(subject, lines),
                       idempotency_key=key)
        except Exception:
            pass

    threading.Thread(target=_run, name=f"notify-{event}", daemon=True).start()


# ------------------------------------------------------------------ hooks
def on_provider_exhausted(provider, until, reason):
    nxt = [NAMES.get(n, n) for n in lp.provider_order()
           if n != provider and os.getenv(f"{n.upper()}_API_KEY")]
    when = f"{until:%Y-%m-%d %H:%M} UTC" if until else "the next reset"
    lines = [reason or f"{provider} reports no credits left.",
             f"Paused until {when}.",
             f"Now falling back to: {', '.join(nxt) or 'no other provider configured'}."]
    stamp = until.strftime("%Y%m%d%H") if until else datetime.now().strftime("%Y%m")
    alert("exhausted", f"exhausted-{provider}-{stamp}",
          f"LeadFinder: {NAMES.get(provider, provider)} credits ran out", lines)


def on_job_done(job):
    counts = {}
    for r in job.get("rows", []):
        if r.get("state") == "done":
            counts[r["status"]] = counts.get(r["status"], 0) + 1
    name = job.get("filename") or job["id"]
    lines = [f"Job: {name}",
             f"Rows: {job.get('total', 0)}",
             f"Valid: {counts.get('valid', 0)} · Risky: {counts.get('risky', 0)} · "
             f"Not found: {counts.get('not_found', 0)}"]
    alert("job_done", f"job-done-{job['id']}", f"LeadFinder: job finished ({name})", lines)


def on_job_paused(job_id, reason):
    alert("job_paused", f"job-paused-{job_id}-{datetime.now():%Y%m%d}",
          "LeadFinder: job paused", [f"Job {job_id} paused.", reason or ""])
