# LeadFinder

Find and verify professional emails. **LeadOcean is the main source**; Apollo, Prospeo and Hunter are used automatically when LeadOcean runs out or is paused. Sign in with Google or a one-time email code (sent with Resend).

## How a lead is found

```
cache ─► LeadOcean ─► Apollo ─► Prospeo ─► Hunter ─► pattern guess (needs Reoon)
          │ order set by PROVIDER_ORDER / Settings → Options → Search order
          └ 402 (free allowance spent) or 429 fair-use pace → paused, next source used,
            alert email sent; LeadOcean comes back by itself at X-Quota-Reset
```

- **Name + domain:** LeadOcean people search (`q` = name, `domain` = company) → matching person → `/v2/people/email/work`.
- **LinkedIn URL:** LeadOcean `/v1/people/enrich` with `reveal_email`, then Prospeo / Apollo.
- **Verification:** emails LeadOcean marks `verified` are trusted as valid (no Reoon credit spent; set `LEADOCEAN_REVERIFY=1` to re-check). Apollo / Prospeo / Hunter results and pattern guesses go through Reoon. Without a Reoon key, unconfirmed emails are saved as *risky*.
- **Credits:** LeadOcean bills one record per search row returned and per email lookup; the app counts that from each response. Free plan = 1,000 records, once. On a paid plan set `LEADOCEAN_LIMIT` high. *Dashboard → Check LeadOcean account* shows the real numbers.

## Sign-in

Only addresses in `ALLOWED_EMAILS` get in (`you@gmail.com, @yourcompany.com`). If it is empty, nobody can sign in with Google or a code.

**Google**
1. console.cloud.google.com → APIs & Services → OAuth consent screen (External, add yourself as a test user or publish).
2. Credentials → Create credentials → OAuth client ID → *Web application*.
3. Authorized redirect URI: `https://<your-domain>/auth/google/callback`.
4. Put the client ID and secret in `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.

Behind Caddy/nginx set `TRUST_PROXY=1` (or set `GOOGLE_REDIRECT_URI` explicitly) so the redirect is `https`.

**Email code** — turns on when `RESEND_API_KEY` + `RESEND_FROM` are set: a 6-digit code, 10 minutes, 5 tries, one per minute.

**Password** — `APP_PASSWORD` still works if set; leave it empty to turn it off.

## Resend

Used for sign-in codes and alerts to `NOTIFY_EMAIL`: a source ran out (and which one is used next), a job finished, a job paused. Choose events in Settings or with `NOTIFY_EVENTS`. `RESEND_FROM` must be on a domain verified in Resend.

Resend is **not** used to email leads: its Acceptable Use Policy forbids cold outreach and scraped lists, so sending prospects through it risks the account. Push leads to Instantly, Smartlead or lemlist (Automation tab) instead.

## Run

```bash
cp .env.example .env      # fill in SECRET_KEY, ALLOWED_EMAILS, GOOGLE_*, LEADOCEAN_API_KEY, RESEND_*, GOOGLE_PLACES_API_KEY
docker compose --profile https up -d --build     # with Caddy + DOMAIN for HTTPS
# or: pip install -r requirements.txt && python app.py   (dev, http://127.0.0.1:5000)
python -m unittest discover tests -v             # all HTTP calls are mocked
```

API keys, limits, order and Resend settings can also be set in the UI (stored encrypted with `SECRET_KEY`). Google client ID/secret and `ALLOWED_EMAILS` are server-only on purpose.

## Inbound leads (website chat, forms, n8n)

`POST /api/leads/inbound` saves a person who asked to be contacted. Authenticate with an API token (Settings → API tokens) as `Authorization: Bearer lf_...`.

```json
{"email": "priya@salonglow.in", "name": "Priya Sharma", "phone": "+91 98765 43210",
 "company": "Salon Glow", "score": 80, "page": "https://zealcoder.in/#work",
 "summary": "Wants Instagram DM automation", "recording_url": "https://clarity.microsoft.com/...",
 "chat_url": "https://chat.zealcoder.in/admin#sid", "source": "website-chat"}
```

Email or phone is required. The email is checked with Reoon when a key is set (otherwise saved as *risky*); no LeadOcean/Apollo credits are spent. The lead gets pipeline **interested**, tags `inbound,<source>`, and a dated line in its notes; a later call for the same person adds a new line and keeps a `replied`/`closed` stage. A first-time lead sends the **New inbound lead** email alert (Settings → Alerts).

## Leads: delete, score, live lookup

- `POST /api/leads/delete` with `{"leads": [{"first_name", "last_name", "domain"}]}` deletes leads and their stage/tags/notes. The UI waits 5 seconds (Undo) before sending it.
- Every lead has a **score** (0-100) shown as Hot (70+), Warm (40+) or Cold. It is worked out from the email status, the stage and the inbound tag, unless you set Hot/Warm/Cold yourself or the website chat sends a `score`. `POST /api/leads/meta` takes `score` (`hot`, `warm`, `cold`, `auto` or a number) and changes only the fields you send. `/api/history` accepts `temp=hot|warm|cold` and `limit`.
- `GET /api/leads/lookup?first=&last=&domain=` says whether a person is already saved; the Find page calls it while you type so you don't spend credits twice.

## Local businesses from Google Maps

The **Maps** page searches Google Maps through the official Places API (New), Text Search: type "dental clinic in Jalandhar", tick the businesses, **Save to My leads**. Each lead gets stage *New*, tags `gmaps` + your tag, phone, a WhatsApp link for Indian mobile numbers, the Maps link, and rating, reviews, website and address in its notes. A business already saved is marked and skipped.

1. console.cloud.google.com → your project → enable **Places API (New)** and turn on billing (Google requires it even for free use).
2. Credentials → Create API key → restrict it to Places API (New) (and to your server's IP if you like).
3. Paste it in Settings → API keys → Google Places.

One search = one Text Search call, up to 20 businesses ("Load 20 more" is another call). Asking for phone, website and rating puts it in Google's *Text Search Enterprise* SKU: 1,000 free calls a month, then billed by Google. `PLACES_LIMIT` (Settings → Monthly limits, default 1000) stops searches at that count each month. Endpoints: `POST /api/places/search` `{query, page_token}`, `POST /api/places/save` `{places, tag}`, `GET /api/places/usage`.

## Leads from Instagram, WhatsApp and LinkedIn

- **Autopilot (Instagram DMs, comments, WhatsApp):** Automation → *Get leads from your other apps* → **Create Autopilot key**. Paste the key and this app's address into Autopilot's home page → *Send leads to LeadFinder*. Autopilot then posts each new person to `/api/leads/inbound` with `channel` = `instagram` or `whatsapp`, their handle or number, and the message. A person is recognised again by any handle, number or email, so an email they type later joins the same lead.
- **LinkedIn:** drag the **Save to LeadFinder** button (Automation page) to your bookmarks bar. On a LinkedIn profile, click it: a LeadFinder tab opens to save the person for free, or save and find their email (one credit, `POST /api/leads/find-email`).
- Extra fields on `/api/leads/inbound`: `channel`, `instagram`, `instagram_id`, `whatsapp`, `linkedin_url`, `headline`, `text`, `stage` (`new` keeps a lead out of *Interested*; a stage never moves backwards). `/api/history` takes `channel=instagram|whatsapp|linkedin|website|finder` and each row lists its `channels` with profile links.

### Through n8n (Lead Router)

Autopilot's home page can build an n8n **Lead Router** in one click (see the insta repo, `n8n/lead-router.json`). It then sends Instagram and WhatsApp events to n8n instead of here; n8n saves each person here, adds a row to the *All Leads* Google Sheet tab and sends a Telegram alert when the inbound answer has `became_hot: true`. Autopilot also sets `leads_hook_url` here, so leads saved in this app (LinkedIn bookmark, `lead.inbound`; email found, `lead.updated`) reach the same router. Calls made with an API token never trigger it, so there are no loops. Inbound answers now include `lead.score`, `lead.temp`, `lead.lead_id` (stable across a LinkedIn lead moving to its company domain), `became_hot` and `app_url`.

### Contacted when an email goes out (Zealmail)

Stages run **New → Interested → Contacted → Replied → Closed**. `POST /api/leads/contacted` with `{"to": "…"}` (or `{"emails": [...]}`, optional `subject`) moves every saved lead with one of those emails to *Contacted* (never backwards), tags it `emailed` and adds a note. The n8n Lead Router calls it for Zealmail's `message.outbound` webhook. An inbound lead keeps its score when it moves from Interested to Contacted.
