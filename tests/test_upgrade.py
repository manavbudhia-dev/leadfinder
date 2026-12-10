"""LeadOcean waterfall, Google / email-code sign-in and Resend alerts — all HTTP mocked."""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test_leads.db"))

import app as webapp
import auth
import lead_pipeline as lp
import notify

CLEAR = ["APP_PASSWORD", "SECRET_KEY", "PROVIDER_ORDER", "PATTERN_FIRST", "PATTERN_GUESS",
         "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ALLOWED_EMAILS", "GOOGLE_REDIRECT_URI",
         "RESEND_API_KEY", "RESEND_FROM", "NOTIFY_EMAIL", "NOTIFY_EVENTS", "EMAIL_LOGIN",
         "LEADOCEAN_REVERIFY", "LEADOCEAN_LIMIT", "APOLLO_LIMIT", "WEBHOOK_URL", "PUSH_VALID"]


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.ok = 200 <= status < 300
        self.content = b"x"
        self.text = str(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise lp.requests.HTTPError(str(self.status_code))


def reset_db():
    for _ in range(50):
        try:
            if os.path.exists(lp.DB_PATH):
                os.remove(lp.DB_PATH)
            return
        except PermissionError:
            time.sleep(0.1)


SEARCH_HIT = {"success": True, "meta": {"credits": 2}, "data": [
    {"profile_data": {"profile_first_name": "Someone", "profile_last_name": "Else"},
     "meta": {"source_ids": {"person_id": "111"}}},
    {"profile_data": {"profile_first_name": "Patrick", "profile_last_name": "Collison"},
     "meta": {"source_ids": {"person_id": "222"}}},
]}


def work_email(email, status="verified"):
    return {"success": True, "data": {"email": email, "status": status, "verified_batch_date": "2026-11-01"}}


class Base(unittest.TestCase):
    def setUp(self):
        reset_db()
        for env in webapp.KEY_ENVS + CLEAR:
            os.environ.pop(env, None)
        os.environ["PATTERN_GUESS"] = "0"
        webapp._login_fails.clear()
        auth._ip_hits.clear()
        self.client = webapp.app.test_client()


class LeadOceanTest(Base):
    def test_search_then_work_email_trusted_without_reoon(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        calls = []

        def fake(method, url, **kw):
            calls.append((method, url, kw))
            if url.endswith("/v1/people/search"):
                return Resp(200, SEARCH_HIT)
            return Resp(200, work_email("patrick@stripe.com"))

        with mock.patch.object(lp.requests, "request", side_effect=fake), \
             mock.patch.object(lp, "verify") as verify:
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "https://www.stripe.com/"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual((r.json["email"], r.json["status"], r.json["source"]),
                         ("patrick@stripe.com", "valid", "leadocean"))
        verify.assert_not_called()  # LeadOcean "verified" trusted, Reoon credit bacha
        search = calls[0][2]["json"]
        self.assertEqual(search["domain"], ["stripe.com"])
        self.assertEqual(calls[0][2]["headers"]["x-api-key"], "lo")
        self.assertEqual(calls[1][2]["params"], {"contact_id": "222"})  # matching row picked
        used = self.client.get("/api/quota").json
        lo = next(q for q in used if q["provider"] == "leadocean")
        self.assertEqual(lo["used"], 3)  # 2 search records + 1 work-email record
        self.assertEqual(used[0]["provider"], "leadocean")  # order follows PROVIDER_ORDER

    def test_reverify_flag_sends_to_reoon(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        os.environ["REOON_API_KEY"] = "r"
        os.environ["LEADOCEAN_REVERIFY"] = "1"
        with mock.patch.object(lp.requests, "request", side_effect=[
                Resp(200, SEARCH_HIT), Resp(200, work_email("p@stripe.com"))]), \
             mock.patch.object(lp, "verify", return_value="catch_all") as verify:
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
        verify.assert_called_once_with("p@stripe.com")
        self.assertEqual(r.json["status"], "risky")

    def test_catch_all_without_reoon_is_risky(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        with mock.patch.object(lp.requests, "request", side_effect=[
                Resp(200, SEARCH_HIT), Resp(200, work_email("p@stripe.com", "catch_all"))]):
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
        self.assertEqual((r.json["email"], r.json["status"]), ("p@stripe.com", "risky"))

    def test_no_matching_name_no_email_call(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        with mock.patch.object(lp.requests, "request", return_value=Resp(200, SEARCH_HIT)) as req:
            r = self.client.post("/api/find", json={
                "first_name": "Jane", "last_name": "Doe", "domain": "stripe.com"})
        self.assertEqual(r.json["status"], "not_found")
        self.assertEqual(req.call_count, 1)

    def test_402_falls_back_to_apollo_and_alerts(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        os.environ["APOLLO_API_KEY"] = "ap"
        sent = []
        with mock.patch.object(lp.requests, "request", return_value=Resp(402, {"success": False})), \
             mock.patch.object(lp.requests, "post", return_value=Resp(200, {"person": {"email": "p@stripe.com"}})), \
             mock.patch.object(lp, "verify", return_value="valid"), \
             mock.patch.object(lp, "ON_EXHAUSTED", lambda *a: sent.append(a)):
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
            self.assertEqual((r.json["email"], r.json["source"]), ("p@stripe.com", "apollo"))
            self.assertIn("falling back", r.json["log"])
            self.assertEqual(sent[0][0], "leadocean")
            q = {x["provider"]: x for x in self.client.get("/api/quota").json}
            self.assertTrue(q["leadocean"]["exhausted"])
            # Next lead skips LeadOcean without calling it.
            with mock.patch.object(lp.requests, "request") as req:
                self.client.post("/api/find", json={
                    "first_name": "John", "last_name": "Collison", "domain": "stripe.com"})
                req.assert_not_called()

    def test_429_paced_pauses_until_reset(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        paced = Resp(429, {"success": False}, {"X-Quota-State": "paced", "X-Quota-Reset": reset,
                                               "Retry-After": "60"})
        conn = lp.db()
        try:
            with mock.patch.object(lp.requests, "request", return_value=paced):
                self.assertEqual(lp.find_email(conn, "A", "B", "x.com"), (None, "not_found", None))
            self.assertFalse(lp.has_quota(conn, "leadocean"))
            until, reason = lp.paused_until(conn, "leadocean")
            self.assertIn("fair-use", reason)
            self.assertGreater(until, datetime.now(timezone.utc) + timedelta(hours=1))
            # Pause over -> provider is back.
            conn.execute("UPDATE provider_pause SET until=?",
                         ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
            conn.commit()
            self.assertTrue(lp.has_quota(conn, "leadocean"))
        finally:
            conn.close()

    def test_plain_rate_limit_retried_once(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        with mock.patch.object(lp.requests, "request", side_effect=[
                Resp(429, {}, {"Retry-After": "0"}), Resp(200, SEARCH_HIT),
                Resp(200, work_email("p@stripe.com"))]), mock.patch.object(lp.time, "sleep"):
            conn = lp.db()
            try:
                self.assertEqual(lp.find_email(conn, "Patrick", "Collison", "stripe.com")[0], "p@stripe.com")
            finally:
                conn.close()

    def test_custom_order_puts_apollo_first(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        os.environ["APOLLO_API_KEY"] = "ap"
        r = self.client.post("/api/settings", json={"provider_order": "apollo,leadocean"})
        self.assertEqual(r.json["provider_order"][:2], ["apollo", "leadocean"])
        self.assertEqual(self.client.post("/api/settings", json={"provider_order": "nope"}).status_code, 400)

    def test_linkedin_via_leadocean_enrich(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        enrich = {"success": True, "meta": {"credits": 1}, "data": {
            "profile_data": {"profile_first_name": "Patrick", "profile_last_name": "Collison"},
            "contact_data": {"contact_emails": [
                {"email": "pc@gmail.com", "type": "personal", "status": "verified"},
                {"email": "patrick@stripe.com", "type": "work", "status": "verified"}],
                "contact_current_experiences": [{"company_domain": "stripe.com"}]}}}
        with mock.patch.object(lp.requests, "request", return_value=Resp(200, enrich)) as req:
            r = self.client.post("/api/find", json={"linkedin_url": "https://www.linkedin.com/in/pc"})
        self.assertEqual(req.call_args.kwargs["json"], {"linkedin_url": "https://www.linkedin.com/in/pc",
                                                        "reveal_email": True})
        self.assertEqual((r.json["email"], r.json["status"], r.json["domain"]),
                         ("patrick@stripe.com", "valid", "stripe.com"))

    def test_account_proxy(self):
        os.environ["LEADOCEAN_API_KEY"] = "lo"
        with mock.patch.object(webapp.requests, "get",
                               return_value=Resp(200, {"success": True, "data": {"plan": "solo"}})):
            r = self.client.get("/api/leadocean/account")
        self.assertEqual(r.json["account"], {"plan": "solo"})


class GoogleAuthTest(Base):
    def setUp(self):
        super().setUp()
        os.environ.update({"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "sec",
                           "ALLOWED_EMAILS": "me@zealcoder.in, @team.in", "SECRET_KEY": "k"})

    def start(self):
        r = self.client.get("/auth/google")
        self.assertEqual(r.status_code, 302)
        q = parse_qs(urlparse(r.headers["Location"]).query)
        self.assertEqual(q["client_id"], ["cid"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertTrue(q["redirect_uri"][0].endswith("/auth/google/callback"))
        return q["state"][0]

    def callback(self, state, email, verified=True):
        with mock.patch.object(auth.requests, "post", return_value=Resp(200, {"access_token": "at"})) as post, \
             mock.patch.object(auth.requests, "get", return_value=Resp(200, {
                 "email": email, "email_verified": verified, "name": "Manav"})):
            r = self.client.get(f"/auth/google/callback?state={state}&code=abc")
            if post.called:
                self.assertIn("code_verifier", post.call_args.kwargs["data"])
        return r

    def test_requires_login_and_config_is_public(self):
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        cfg = self.client.get("/api/auth/config").json
        self.assertEqual((cfg["google"], cfg["password"]), (True, False))

    def test_allowed_user_signs_in(self):
        r = self.callback(self.start(), "Me@Zealcoder.in")
        self.assertEqual(r.headers["Location"], "/")
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        me = self.client.get("/api/me").json
        self.assertEqual((me["email"], me["method"]), ("me@zealcoder.in", "google"))

    def test_domain_allowlist(self):
        self.callback(self.start(), "anyone@team.in")
        self.assertEqual(self.client.get("/api/settings").status_code, 200)

    def test_not_allowed(self):
        r = self.callback(self.start(), "stranger@gmail.com")
        self.assertIn("/login?error=", r.headers["Location"])
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_unverified_email_rejected(self):
        self.callback(self.start(), "me@zealcoder.in", verified=False)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_bad_state_rejected(self):
        self.start()
        r = self.callback("forged", "me@zealcoder.in")
        self.assertIn("expired", parse_qs(urlparse(r.headers["Location"]).query)["error"][0])
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_empty_allowlist_fails_closed(self):
        os.environ["ALLOWED_EMAILS"] = ""
        self.callback(self.start(), "me@zealcoder.in")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_password_endpoint_off_without_app_password(self):
        r = self.client.post("/api/login", json={"password": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)


class EmailCodeTest(Base):
    def setUp(self):
        super().setUp()
        os.environ.update({"RESEND_API_KEY": "re_x", "RESEND_FROM": "LF <a@zealcoder.in>",
                           "ALLOWED_EMAILS": "me@zealcoder.in", "SECRET_KEY": "k"})

    def ask(self, email="me@zealcoder.in"):
        with mock.patch.object(notify.requests, "post", return_value=Resp(200, {"id": "e1"})) as post:
            r = self.client.post("/api/login/email/start", json={"email": email})
        return r, post

    def test_code_flow(self):
        r, post = self.ask()
        self.assertEqual(r.status_code, 200)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["to"], ["me@zealcoder.in"])
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer re_x")
        code = body["subject"].rsplit(" ", 1)[1]
        bad = self.client.post("/api/login/email/verify", json={"email": "me@zealcoder.in", "code": "000000"
                                                                 if code != "000000" else "111111"})
        self.assertEqual(bad.status_code, 401)
        ok = self.client.post("/api/login/email/verify", json={"email": "me@zealcoder.in", "code": code})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.client.get("/api/me").json["method"], "email")
        # Code is single use.
        self.client.post("/api/logout")
        again = self.client.post("/api/login/email/verify", json={"email": "me@zealcoder.in", "code": code})
        self.assertEqual(again.status_code, 401)

    def test_unknown_email_gets_generic_answer_and_no_mail(self):
        with mock.patch.object(auth.time, "sleep"):
            r, post = self.ask("stranger@gmail.com")
        self.assertEqual(r.status_code, 200)
        post.assert_not_called()

    def test_resend_gap_and_tries_limit(self):
        r, post = self.ask()
        self.assertEqual(self.ask()[0].status_code, 429)
        code = post.call_args.kwargs["json"]["subject"].rsplit(" ", 1)[1]
        wrong = "000000" if code != "000000" else "111111"
        with mock.patch.object(auth.time, "sleep"):
            for _ in range(auth.CODE_MAX_TRIES):
                self.client.post("/api/login/email/verify", json={"email": "me@zealcoder.in", "code": wrong})
            locked = self.client.post("/api/login/email/verify", json={"email": "me@zealcoder.in", "code": code})
        self.assertEqual(locked.status_code, 401)  # too many tries burn the code


class NotifyTest(Base):
    def setUp(self):
        super().setUp()
        os.environ.update({"RESEND_API_KEY": "re_x", "RESEND_FROM": "LF <a@zealcoder.in>",
                           "NOTIFY_EMAIL": "me@zealcoder.in", "APOLLO_API_KEY": "ap"})

    def run_alert(self, fn, *args):
        with mock.patch.object(notify.threading, "Thread") as th:
            fn(*args)
        if not th.called:
            return None
        with mock.patch.object(notify.requests, "post", return_value=Resp(200, {"id": "x"})) as post:
            th.call_args.kwargs["target"]()
        return post

    def test_exhausted_alert_once(self):
        post = self.run_alert(notify.on_provider_exhausted, "leadocean", None, "Out of records")
        body = post.call_args.kwargs["json"]
        self.assertIn("LeadOcean", body["subject"])
        self.assertIn("Apollo", body["text"])
        again = self.run_alert(notify.on_provider_exhausted, "leadocean", None, "Out of records")
        again.assert_not_called()  # deduped

    def test_event_toggle(self):
        os.environ["NOTIFY_EVENTS"] = "job_done"
        self.assertIsNone(self.run_alert(notify.on_provider_exhausted, "leadocean", None, ""))

    def test_settings_roundtrip_and_validation(self):
        r = self.client.post("/api/settings", json={"notify": {"api_key": "bad"}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/settings", json={"notify": {"from": "LF <x@y.in>", "to": "a@b.in, c@d.in",
                                                               "events": ["job_done"]}})
        self.assertEqual(r.json["notify"]["to"], "a@b.in,c@d.in")
        self.assertEqual(r.json["notify"]["events"], ["job_done"])

    def test_test_endpoint(self):
        with mock.patch.object(notify.requests, "post", return_value=Resp(200, {"id": "x"})) as post:
            r = self.client.post("/api/notify/test")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(post.call_args.kwargs["json"]["to"], ["me@zealcoder.in"])


class NotifStateTest(Base):
    def test_read_and_dismiss_persist_per_user(self):
        c = self.client
        self.assertEqual(c.get("/api/notifications/state").json, {"read": [], "dismissed": []})
        c.post("/api/notifications/state", json={"state": "read", "ids": ["a", "b"]})
        c.post("/api/notifications/state", json={"state": "dismissed", "ids": ["b"]})
        c.post("/api/notifications/state", json={"state": "read", "ids": ["b"]})  # never un-dismisses
        st = c.get("/api/notifications/state").json
        self.assertEqual((sorted(st["read"]), st["dismissed"]), (["a"], ["b"]))
        # Another browser (new session, same no-auth user) sees the same state.
        st2 = webapp.app.test_client().get("/api/notifications/state").json
        self.assertEqual(st2["dismissed"], ["b"])
        self.assertEqual(c.post("/api/notifications/state", json={"state": "x", "ids": ["a"]}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
