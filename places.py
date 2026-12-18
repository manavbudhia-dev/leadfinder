"""Local businesses from Google Maps through the official Places API (New), Text Search.

One search = one Text Search call (up to 20 places). Asking for phone, website and rating
puts the call in Google's "Text Search Enterprise" SKU: 1,000 free calls a month per billing
account, then billed. PLACES_LIMIT (default 1000) stops searches at that count each month,
so the free allowance is never passed by accident.

Docs: https://developers.google.com/maps/documentation/places/web-service/text-search
"""
import os
import re
from datetime import date

import requests

URL = "https://places.googleapis.com/v1/places:searchText"
FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.nationalPhoneNumber",
    "places.internationalPhoneNumber", "places.websiteUri", "places.rating", "places.userRatingCount",
    "places.googleMapsUri", "places.businessStatus", "places.primaryTypeDisplayName", "nextPageToken",
])
SCHEMA = "CREATE TABLE IF NOT EXISTS places_usage (month TEXT PRIMARY KEY, used INTEGER)"


class PlacesError(Exception):
    pass


def key():
    return os.getenv("GOOGLE_PLACES_API_KEY", "").strip()


def limit():
    try:
        return max(0, int(os.getenv("PLACES_LIMIT", "1000")))
    except ValueError:
        return 1000


def _month():
    return date.today().strftime("%Y-%m")


def used(conn):
    conn.execute(SCHEMA)
    r = conn.execute("SELECT used FROM places_usage WHERE month=?", (_month(),)).fetchone()
    return r[0] if r else 0


def count_call(conn):
    conn.execute(SCHEMA)
    conn.execute("INSERT INTO places_usage VALUES (?, 1) ON CONFLICT(month) DO UPDATE SET used=used+1", (_month(),))
    conn.commit()


def domain_of(url):
    m = re.match(r"^(?:https?://)?(?:www\.)?([^/?#:]+)", str(url or "").strip().lower())
    host = m.group(1) if m else ""
    # Links to social pages or site builders are not the business's own domain.
    if not host or "." not in host or any(host == d or host.endswith("." + d) for d in (
            "facebook.com", "instagram.com", "google.com", "business.site", "linktr.ee", "wa.me",
            "justdial.com", "practo.com", "youtube.com", "twitter.com", "x.com", "linkedin.com")):
        return ""
    return host


def instagram_of(url):
    m = re.search(r"instagram\.com/([A-Za-z0-9._]{1,30})", str(url or ""))
    return m.group(1).lower() if m and m.group(1).lower() not in ("p", "reel", "explore") else ""


def mobile_in(phone):
    """'+91 98725 95725' -> '919872595725' when it is an Indian mobile (likely on WhatsApp), else ''."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("91") and len(digits) == 12 and digits[2] in "6789":
        return digits
    return ""


def search(query, page_token=""):
    """Returns (places, next_page_token). Raises PlacesError with a readable message."""
    if not key():
        raise PlacesError("Add your Google Places API key in Settings first.")
    body = {"textQuery": query, "pageSize": 20, "languageCode": "en", "regionCode": "IN"}
    if page_token:
        body["pageToken"] = page_token
    try:
        r = requests.post(URL, json=body, timeout=20,
                          headers={"X-Goog-Api-Key": key(), "X-Goog-FieldMask": FIELDS})
    except requests.RequestException:
        raise PlacesError("Couldn't reach Google. Try again.")
    if r.status_code != 200:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        msg = err.get("message") or f"error {r.status_code}"
        if r.status_code in (401, 403):
            msg = ("Google refused the key. Check that Places API (New) is enabled for it and that billing "
                   "is on for the project. Google says: " + msg)
        elif r.status_code == 429:
            msg = "Google's rate limit was hit. Wait a minute and try again."
        raise PlacesError(msg)
    data = r.json()
    out = []
    for p in data.get("places", []):
        website = p.get("websiteUri", "")
        phone = p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber") or ""
        out.append({
            "id": p.get("id", ""),
            "name": (p.get("displayName") or {}).get("text", ""),
            "address": p.get("formattedAddress", ""),
            "phone": phone,
            "phone_local": p.get("nationalPhoneNumber", ""),
            "whatsapp": mobile_in(phone),
            "website": website,
            "domain": domain_of(website),
            "instagram": instagram_of(website),
            "rating": p.get("rating"),
            "reviews": p.get("userRatingCount") or 0,
            "maps_url": p.get("googleMapsUri", ""),
            "category": (p.get("primaryTypeDisplayName") or {}).get("text", ""),
            "open": p.get("businessStatus", "OPERATIONAL") == "OPERATIONAL",
        })
    return out, data.get("nextPageToken", "")
