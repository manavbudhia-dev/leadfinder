"""Instagram accounts as leads.

Paste handles or profile links -> LeadFinder looks each one up with Meta's official
Business Discovery API (followers, posts, bio, website, last post) -> save as leads.

Business Discovery works only through "Instagram API with Facebook Login" (graph.facebook.com):
IG_USER_ID is YOUR Instagram Business/Creator account id (linked to a Facebook Page) and
IG_GRAPH_TOKEN a Facebook user/page/system-user token with instagram_basic + pages_show_list.
It returns data only for Business and Creator accounts; personal accounts come back without stats.
Without a token the page still works: handles are saved without stats.

Docs: https://developers.facebook.com/docs/instagram-platform/instagram-api-with-facebook-login/business-discovery
"""
import os
import re
from datetime import datetime, timezone

import requests

GRAPH = "https://graph.facebook.com/v25.0"
FIELDS = ("business_discovery.username({u}){{username,name,biography,website,followers_count,follows_count,"
          "media_count,profile_picture_url,media.limit(12){{timestamp,like_count,comments_count,permalink}}}}")
HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
NOT_HANDLES = {"p", "reel", "reels", "explore", "stories", "tv", "accounts", "direct", "share"}


class IGError(Exception):
    pass


def configured():
    return bool(os.getenv("IG_USER_ID", "").strip() and os.getenv("IG_GRAPH_TOKEN", "").strip())


def parse_handles(text):
    """'@mansibakestudio', 'mansibakestudio', 'https://www.instagram.com/mansibakestudio/?igsh=..' -> handles,
    in order, without duplicates. Anything that isn't a valid handle is returned in the second list."""
    out, bad = [], []
    for raw in re.split(r"[\s,;]+", str(text or "")):
        raw = raw.strip()
        if not raw:
            continue
        m = re.search(r"instagram\.com/([^/?#\s]+)", raw, re.I)
        h = (m.group(1) if m else raw).lstrip("@").strip().lower().rstrip(".")
        if HANDLE_RE.fullmatch(h) and h not in NOT_HANDLES:
            if h not in out:
                out.append(h)
        else:
            bad.append(raw[:60])
    return out, bad


def _days_ago(ts):
    try:
        t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")
    except (TypeError, ValueError):
        return None
    return max(0, (datetime.now(timezone.utc) - t).days)


def summarize(handle, bd):
    """Business Discovery JSON -> the flat profile the UI and the lead notes use."""
    media = (bd.get("media") or {}).get("data") or []
    ages = [d for d in (_days_ago(m.get("timestamp")) for m in media) if d is not None]
    likes = [m.get("like_count") or 0 for m in media if "like_count" in m]
    return {
        "handle": handle, "found": True,
        "name": bd.get("name") or "", "bio": bd.get("biography") or "", "website": bd.get("website") or "",
        "followers": bd.get("followers_count"), "following": bd.get("follows_count"), "posts": bd.get("media_count"),
        "picture": bd.get("profile_picture_url") or "",
        "last_post_days": min(ages) if ages else None,
        "posts_30d": sum(1 for d in ages if d <= 30),
        "avg_likes": round(sum(likes) / len(likes)) if likes else None,
        "url": f"https://www.instagram.com/{handle}/",
    }


def basic(handle, note=""):
    return {"handle": handle, "found": False, "note": note, "name": "", "bio": "", "website": "",
            "followers": None, "following": None, "posts": None, "picture": "", "last_post_days": None,
            "posts_30d": None, "avg_likes": None, "url": f"https://www.instagram.com/{handle}/"}


def lookup(handle):
    """One Business Discovery call. Returns a profile dict; raises IGError only for problems with
    our own key/setup (so the caller can stop instead of failing every handle the same way)."""
    if not configured():
        return basic(handle, "Add Instagram API details in Settings to see followers and posts.")
    try:
        r = requests.get(f"{GRAPH}/{os.getenv('IG_USER_ID').strip()}", timeout=20, params={
            "fields": FIELDS.format(u=handle), "access_token": os.getenv("IG_GRAPH_TOKEN").strip()})
    except requests.RequestException:
        return basic(handle, "Couldn't reach Instagram. Try again.")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code == 200 and data.get("business_discovery"):
        return summarize(handle, data["business_discovery"])
    err = data.get("error") or {}
    code, sub, msg = err.get("code"), err.get("error_subcode"), err.get("message") or f"error {r.status_code}"
    if code == 190 or r.status_code == 401:
        raise IGError("The Instagram token has expired or is wrong. Put a new one in Settings.")
    if code in (4, 17, 32, 613):
        raise IGError("Instagram's hourly limit was hit. Wait a while and try again.")
    if code == 10 or code == 200:
        raise IGError("The token is missing a permission (instagram_basic, pages_show_list). Meta says: " + msg)
    # 110/2207013 and friends: the handle doesn't exist or is a personal account.
    if code == 110 or sub == 2207013 or "Cannot find User" in msg or "cannot be found" in msg.lower():
        return basic(handle, "Personal account or wrong handle: no stats from Instagram.")
    return basic(handle, "Instagram said: " + msg[:160])
