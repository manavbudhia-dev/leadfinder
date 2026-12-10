"""LinkedIn URL se email lookup (LeadOcean / Apollo / Prospeo), quota + verify ke saath.
lead_pipeline ka waterfall reuse hota hai verify/quota helpers ke liye.
"""
import os

import requests

import lead_pipeline as lp

TIMEOUT = 30


def _leadocean(url):
    """POST /v1/people/enrich with reveal_email -> best work email + name + company domain."""
    body = lp.leadocean_request("POST", "/v1/people/enrich",
                                json_body={"linkedin_url": url, "reveal_email": True})
    data = (body or {}).get("data") or {}
    prof = data.get("profile_data") or {}
    contact = data.get("contact_data") or {}
    emails = [e for e in (contact.get("contact_emails") or []) if e and e.get("email")]
    # Work email at the current employer first, then whatever is held (best first).
    emails.sort(key=lambda e: 0 if e.get("type") == "work" else 1)
    if not emails:
        return None
    best = emails[0]
    first = prof.get("profile_first_name") or ""
    last = prof.get("profile_last_name") or ""
    if not (first or last) and prof.get("profile_full_name"):
        first, _, last = prof["profile_full_name"].partition(" ")
    jobs = contact.get("contact_current_experiences") or []
    domain = (jobs[0].get("company_domain") if jobs else "") or ""
    return {"email": best["email"], "first_name": first, "last_name": last,
            "domain": domain.strip(), "provider_status": str(best.get("status") or "").lower()}


def _prospeo(url):
    r = requests.post(
        "https://api.prospeo.io/enrich-person",
        headers={"X-KEY": os.environ["PROSPEO_API_KEY"], "Content-Type": "application/json"},
        json={"only_verified_email": True, "enrich_mobile": False,
              "data": {"linkedin_url": url}},
        timeout=TIMEOUT,
    )
    if r.status_code == 429:
        raise lp.QuotaExhausted("prospeo")
    try:
        body = r.json()
    except ValueError:
        return None
    if body.get("error"):
        if "CREDIT" in str(body.get("error_code", "")).upper():
            raise lp.QuotaExhausted("prospeo")
        return None
    person = body.get("person") or {}
    email = person.get("email")
    if isinstance(email, dict):
        email = email.get("email")
    return {"email": email, "first_name": person.get("first_name", ""),
            "last_name": person.get("last_name", ""),
            "domain": (person.get("company_website") or "").strip()} if email else None


def _apollo(url):
    r = requests.post(
        "https://api.apollo.io/api/v1/people/match",
        headers={"x-api-key": os.environ["APOLLO_API_KEY"], "Content-Type": "application/json"},
        json={"linkedin_url": url},
        timeout=TIMEOUT,
    )
    if r.status_code in (402, 429):
        raise lp.QuotaExhausted("apollo")
    if r.status_code != 200:
        return None
    person = r.json().get("person") or {}
    email = person.get("email")
    if not email or any(p in email for p in lp.PLACEHOLDER_EMAILS):
        return None
    org = person.get("organization") or {}
    return {"email": email, "first_name": person.get("first_name", ""),
            "last_name": person.get("last_name", ""),
            "domain": (org.get("website_url") or "").strip()}


LOOKUP = [("leadocean", _leadocean, "LEADOCEAN_API_KEY"),
          ("prospeo", _prospeo, "PROSPEO_API_KEY"),
          ("apollo", _apollo, "APOLLO_API_KEY")]
LOOKUP_KEYS = [env for _, _, env in LOOKUP]


def ordered_lookup():
    by_name = {x[0]: x for x in LOOKUP}
    return [by_name[n] for n in lp.provider_order() if n in by_name]


def find_by_linkedin(conn, url):
    """Returns (person_dict, status, source, log_lines). person None = not found."""
    tried, fallback, logs = set(), None, []
    for name, func, env in ordered_lookup():
        if not os.getenv(env):
            continue
        if not lp.has_quota(conn, name):
            logs.append(f"  - {name}: quota used up / paused, skipping")
            continue
        lp.COST.n = None
        try:
            person = func(url)
        except lp.QuotaExhausted as exc:
            exc.provider = name
            logs.append(lp.handle_exhausted(conn, exc))
            continue
        except requests.RequestException as exc:
            logs.append(f"  - {name}: network error ({exc})")
            continue
        finally:
            spent = getattr(lp.COST, "n", None)
            if spent:
                lp.bump(conn, name, spent)
        if not person:
            logs.append(f"  - {name}: no match")
            continue
        if spent is None:
            lp.bump(conn, name)
        email = person["email"].strip().lower()
        person["email"] = email
        if email in tried:
            continue
        tried.add(email)
        status, note = lp.provider_verdict(email, person.pop("provider_status", None))
        logs.append(f"  - {name}: {email} -> {note}")
        if status in lp.VALID:
            return person, "valid", name, logs
        if status in lp.RISKY and fallback is None:
            fallback = (person, "risky", name)
    if fallback:
        return fallback[0], fallback[1], fallback[2], logs
    return None, "not_found", None, logs