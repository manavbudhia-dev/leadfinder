"""API + pipeline tests with mocked providers — no real API credits used.
Run:  python -m unittest discover tests -v
"""
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test_leads.db")

import app as webapp
import backup
import jobs
import lead_pipeline as lp
import linkedin
import outreach
import settings_store
import sheets
import throttle


def reset_db():
    # worker thread kabhi-kabhi connection hold karta hai (Windows file lock)
    for _ in range(50):
        try:
            if os.path.exists(lp.DB_PATH):
                os.remove(lp.DB_PATH)
            return
        except PermissionError:
            time.sleep(0.1)
    raise RuntimeError("DB reset nahi ho paya")


def wait_job(client, job_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = client.get(f"/api/jobs/{job_id}").json
        if j.get("status") in ("done", "paused"):
            return j
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} timeout")


class BaseTest(unittest.TestCase):
    def setUp(self):
        reset_db()
        for env in webapp.KEY_ENVS + ["APP_PASSWORD", "WEBHOOK_URL", "PUSH_VALID", "SECRET_KEY",
                                      "OUTREACH_PROVIDER", "OUTREACH_API_KEY", "OUTREACH_CAMPAIGN",
                                      "GOOGLE_SERVICE_ACCOUNT_JSON", "PROVIDER_ORDER", "PATTERN_FIRST",
                                      "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ALLOWED_EMAILS",
                                      "RESEND_API_KEY", "RESEND_FROM", "NOTIFY_EMAIL", "LEADOCEAN_REVERIFY", "PLACES_LIMIT", "OUTREACH_DAILY"]:
            os.environ.pop(env, None)
        os.environ["PATTERN_GUESS"] = "0"
        for p in ("HUNTER", "PROSPEO", "APOLLO", "LEADOCEAN"):
            os.environ.pop(f"{p}_LIMIT", None)
        webapp._login_fails.clear()
        webapp.auth._ip_hits.clear()
        self.client = webapp.app.test_client()

    def set_fake_keys(self):
        os.environ["REOON_API_KEY"] = "fake"
        os.environ["HUNTER_API_KEY"] = "fake"


class ApiTest(BaseTest):
    def test_settings_masks_keys(self):
        os.environ["REOON_API_KEY"] = "secret-value"
        r = self.client.get("/api/settings")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["keys"]["REOON_API_KEY"])
        self.assertNotIn("secret-value", r.get_data(as_text=True))

    def test_settings_save(self):
        r = self.client.post("/api/settings", json={
            "keys": {"REOON_API_KEY": "abc"}, "limits": {"hunter": 10}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(os.environ["REOON_API_KEY"], "abc")
        self.assertEqual(os.environ["HUNTER_LIMIT"], "10")

    def test_settings_bad_limit(self):
        r = self.client.post("/api/settings", json={"limits": {"hunter": "oops"}})
        self.assertEqual(r.status_code, 400)

    def test_settings_flags_and_webhook(self):
        r = self.client.post("/api/settings", json={
            "flags": {"pattern_guess": True, "push_valid": True},
            "webhook_url": "https://hooks.example.com/x"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["flags"]["pattern_guess"])
        self.assertTrue(r.json["flags"]["push_valid"])
        self.assertTrue(r.json["webhook_set"])
        self.assertNotIn("hooks.example.com", r.get_data(as_text=True))
        os.environ.pop("PATTERN_GUESS", None)
        settings_store.load_into_env()
        self.assertEqual(os.environ["PATTERN_GUESS"], "1")
        self.assertEqual(os.environ["WEBHOOK_URL"], "https://hooks.example.com/x")

    def test_settings_bad_webhook(self):
        r = self.client.post("/api/settings", json={"webhook_url": "ftp://nope"})
        self.assertEqual(r.status_code, 400)

    def test_find_requires_fields(self):
        r = self.client.post("/api/find", json={"first_name": "A"})
        self.assertEqual(r.status_code, 400)

    def test_find_requires_keys(self):
        r = self.client.post("/api/find", json={
            "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Reoon", r.json["error"])

    def test_find_happy_and_cache(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", return_value=("p@stripe.com", "valid", "hunter")) as m:
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "https://www.stripe.com/"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json["email"], "p@stripe.com")
            self.assertEqual(r.json["status"], "valid")
            self.assertEqual(m.call_count, 1)
            self.assertEqual(m.call_args.args[3], "stripe.com")  # domain cleaned
            r2 = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
            self.assertEqual(m.call_count, 1)  # cached, no second lookup
            self.assertIn("Already found", r2.json["log"])
        hist = self.client.get("/api/history").json
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["email"], "p@stripe.com")

    def test_pattern_guess_skips_paid_providers(self):
        self.set_fake_keys()
        os.environ["PATTERN_GUESS"] = "1"
        os.environ["PATTERN_FIRST"] = "1"
        self.addCleanup(os.environ.pop, "PATTERN_FIRST", None)
        with mock.patch.object(lp, "verify", return_value="valid") as v, \
             mock.patch.object(lp, "find_email") as finder:
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
            self.assertEqual(r.json["email"], "patrick.collison@stripe.com")
            self.assertEqual(r.json["source"], "pattern")
            finder.assert_not_called()  # credits bache
            self.assertEqual(v.call_count, 1)  # pehla guess hi valid

    def test_pattern_risky_then_provider_valid(self):
        self.set_fake_keys()
        os.environ["PATTERN_GUESS"] = "1"
        with mock.patch.object(lp, "verify", return_value="catch_all"), \
             mock.patch.object(lp, "find_email", return_value=("real@stripe.com", "valid", "hunter")):
            r = self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
            self.assertEqual(r.json["email"], "real@stripe.com")
            self.assertEqual(r.json["status"], "valid")

    def test_webhook_auto_push_on_valid(self):
        self.set_fake_keys()
        os.environ["PUSH_VALID"] = "1"
        os.environ["WEBHOOK_URL"] = "https://hooks.example.com/x"
        with mock.patch.object(lp, "find_email", return_value=("p@stripe.com", "valid", "hunter")), \
             mock.patch.object(webapp.requests, "post") as post:
            post.return_value.ok = True
            post.return_value.status_code = 200
            self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
            post.assert_called_once()
            payload = post.call_args.kwargs["json"]
            self.assertEqual(payload["email"], "p@stripe.com")
            self.assertEqual(payload["event"], "lead.valid")

    def test_manual_push(self):
        self.set_fake_keys()
        os.environ["WEBHOOK_URL"] = "https://hooks.example.com/x"
        with mock.patch.object(lp, "find_email", return_value=("p@stripe.com", "valid", "hunter")):
            self.client.post("/api/find", json={
                "first_name": "Patrick", "last_name": "Collison", "domain": "stripe.com"})
        with mock.patch.object(webapp.requests, "post") as post:
            post.return_value.ok = True
            post.return_value.status_code = 200
            r = self.client.post("/api/push", json={})
            self.assertEqual(r.json, {"pushed": 1, "failed": 0, "total": 1})

    def test_quota_alerts_flags(self):
        os.environ["HUNTER_LIMIT"] = "2"
        r = self.client.get("/api/quota")
        self.assertEqual(r.status_code, 200)
        hunter = next(q for q in r.json if q["provider"] == "hunter")
        self.assertEqual(hunter["remaining"], 2)
        self.assertTrue(hunter["low"])  # <= max(2, 10%)
        self.assertFalse(hunter["exhausted"])

    def test_stats(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", side_effect=[
            ("a@x.com", "valid", "hunter"), (None, "not_found", None)]):
            self.client.post("/api/find", json={"first_name": "A", "last_name": "B", "domain": "x.com"})
            self.client.post("/api/find", json={"first_name": "C", "last_name": "D", "domain": "y.com"})
        r = self.client.get("/api/stats")
        self.assertEqual(r.json["status_counts"], {"valid": 1, "not_found": 1})
        self.assertEqual(len(r.json["daily"]), 2)

    def test_concurrent_quota_and_history_on_fresh_db(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(self.client.get, "/api/quota")
            f2 = pool.submit(self.client.get, "/api/history")
            self.assertEqual(f1.result().status_code, 200)
            self.assertEqual(f2.result().status_code, 200)


class JobsTest(BaseTest):
    def upload(self, csv_bytes, name="leads.csv"):
        return self.client.post("/api/jobs", data={"file": (io.BytesIO(csv_bytes), name)})

    def test_job_missing_columns(self):
        self.set_fake_keys()
        r = self.upload(b"name,company\nX,Y\n")
        self.assertEqual(r.status_code, 400)
        self.assertIn("missing", r.json["error"])

    def test_job_runs_in_background(self):
        self.set_fake_keys()
        csv_data = (b"first_name,last_name,domain,company\n"
                    b"Patrick,Collison,stripe.com,Stripe\n"
                    b"John,Doe,example.com,Example\n")
        with mock.patch.object(lp, "find_email", side_effect=[
            ("p@stripe.com", "valid", "hunter"),
            (None, "not_found", None),
        ]):
            r = self.upload(csv_data)
            self.assertEqual(r.status_code, 200)
            job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["done"], 2)
        rows = job["rows"]
        self.assertEqual([x["status"] for x in rows], ["valid", "not_found"])
        self.assertEqual(rows[0]["company"], "Stripe")  # extra CSV column preserved
        listing = self.client.get("/api/jobs").json
        self.assertEqual(listing[0]["id"], r.json["job_id"])

    def test_job_failed_row_then_retry(self):
        self.set_fake_keys()
        csv_data = b"first_name,last_name,domain\nA,B,x.com\n"
        with mock.patch.object(lp, "find_email", side_effect=RuntimeError("network boom")):
            r = self.upload(csv_data)
            job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["rows"][0]["state"], "failed")
        self.assertIn("network boom", job["rows"][0]["log"])
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            rr = self.client.post(f"/api/jobs/{r.json['job_id']}/resume", json={})
            self.assertEqual(rr.status_code, 200)
            job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["rows"][0]["state"], "done")
        self.assertEqual(job["rows"][0]["email"], "a@x.com")

    def test_job_auto_pause_and_resume(self):
        self.set_fake_keys()
        os.environ["HUNTER_LIMIT"] = "0"  # sab credits khatam, pattern off
        r = self.upload(b"first_name,last_name,domain\nA,B,x.com\n")
        job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["status"], "paused")
        self.assertIn("credits are used up", job["error"])
        self.assertEqual(job["rows"][0]["state"], "pending")  # kuch kharch nahi hua
        os.environ["HUNTER_LIMIT"] = "5"
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            self.client.post(f"/api/jobs/{r.json['job_id']}/resume", json={})
            job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["rows"][0]["email"], "a@x.com")

    def test_resume_after_restart(self):
        self.set_fake_keys()
        conn = lp.db()
        try:
            conn.executescript(jobs.SCHEMA)
            conn.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                         ("restartjob", "batch", "running", 1, "2026-10-30", "old.csv", None))
            conn.execute("INSERT INTO job_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("restartjob", 0, "A", "B", "x.com", "", "{}", "", "", "", "pending", ""))
            conn.commit()
        finally:
            conn.close()
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            jobs.recover_interrupted()  # simulated redeploy
            job = wait_job(self.client, "restartjob")
        self.assertEqual(job["status"], "done")

    def test_reverify_single_invalidates(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            self.client.post("/api/find", json={"first_name": "A", "last_name": "B", "domain": "x.com"})
        with mock.patch.object(lp, "verify", return_value="invalid"):
            r = self.client.post("/api/reverify", json={
                "first_name": "A", "last_name": "B", "domain": "x.com"})
        self.assertEqual(r.json["status"], "not_found")
        self.assertEqual(r.json["email"], "")
        hist = self.client.get("/api/history").json
        self.assertEqual(hist[0]["status"], "not_found")

    def test_reverify_bulk_job(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", return_value=("risky@x.com", "risky", "hunter")):
            self.client.post("/api/find", json={"first_name": "A", "last_name": "B", "domain": "x.com"})
        with mock.patch.object(lp, "verify", return_value="valid"):
            r = self.client.post("/api/reverify-bulk", json={"status": "risky"})
            self.assertEqual(r.status_code, 200)
            job = wait_job(self.client, r.json["job_id"])
        self.assertEqual(job["kind"], "reverify")
        self.assertEqual(job["rows"][0]["status"], "valid")
        hist = self.client.get("/api/history").json
        self.assertEqual(hist[0]["status"], "valid")  # leads table updated

    def test_history_filter_and_export(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", side_effect=[
            ("a@x.com", "valid", "hunter"), (None, "not_found", None)]):
            self.client.post("/api/find", json={"first_name": "Alice", "last_name": "B", "domain": "x.com"})
            self.client.post("/api/find", json={"first_name": "Bob", "last_name": "C", "domain": "y.com"})
        r = self.client.get("/api/history?status=valid")
        self.assertEqual(len(r.json), 1)
        self.assertEqual(r.json[0]["first_name"], "Alice")
        r = self.client.get("/api/history?q=alice")
        self.assertEqual(len(r.json), 1)
        r = self.client.get("/api/history/export?status=valid")
        self.assertEqual(r.status_code, 200)
        text = r.get_data(as_text=True)
        self.assertIn("first_name,last_name,domain,email,status,source,found_at", text)
        self.assertIn("a@x.com", text)
        self.assertNotIn("Bob", text)


class AuthTest(unittest.TestCase):
    def setUp(self):
        reset_db()
        os.environ["APP_PASSWORD"] = "s3cret-pass"
        webapp._login_fails.clear()
        self.client = webapp.app.test_client()

    def tearDown(self):
        os.environ.pop("APP_PASSWORD", None)

    def test_healthz_public(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_api_requires_login(self):
        r = self.client.get("/api/settings")
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.json["login"])

    def test_page_redirects_to_login(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_wrong_password(self):
        r = self.client.post("/api/login", json={"password": "galat"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_login_logout_flow(self):
        r = self.client.post("/api/login", json={"password": "s3cret-pass"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.client.post("/api/logout")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_no_password_means_dev_mode(self):
        os.environ.pop("APP_PASSWORD", None)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)


class SecurityTest(BaseTest):
    def test_encryption_at_rest(self):
        os.environ["SECRET_KEY"] = "test-secret-key"
        self.client.post("/api/settings", json={"keys": {"REOON_API_KEY": "super-secret"}})
        conn = lp.db()
        try:
            raw = conn.execute("SELECT value FROM settings WHERE key='REOON_API_KEY'").fetchone()["value"]
        finally:
            conn.close()
        self.assertTrue(raw.startswith("enc:"))
        self.assertNotIn("super-secret", raw)
        os.environ.pop("REOON_API_KEY", None)
        settings_store.load_into_env()
        self.assertEqual(os.environ["REOON_API_KEY"], "super-secret")

    def test_wrong_secret_key_does_not_leak_garbage(self):
        os.environ["SECRET_KEY"] = "key-one"
        settings_store.save({"REOON_API_KEY": "abc"})
        os.environ["SECRET_KEY"] = "key-two"
        os.environ.pop("REOON_API_KEY", None)
        settings_store.load_into_env()
        self.assertNotIn("REOON_API_KEY", os.environ)  # recover nahi hua, garbage nahi gaya

    def test_login_lockout(self):
        os.environ["APP_PASSWORD"] = "right-pass"
        for _ in range(webapp.LOGIN_MAX_FAILS):
            r = self.client.post("/api/login", json={"password": "wrong"})
            self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/login", json={"password": "right-pass"})
        self.assertEqual(r.status_code, 429)  # sahi password bhi lockout mein block
        webapp._login_fails.clear()
        r = self.client.post("/api/login", json={"password": "right-pass"})
        self.assertEqual(r.status_code, 200)

    def test_api_token_flow(self):
        os.environ["APP_PASSWORD"] = "pw"
        self.client.post("/api/login", json={"password": "pw"})
        r = self.client.post("/api/tokens", json={"name": "script"})
        token = r.json["token"]
        self.assertTrue(token.startswith("lf_"))
        listing = self.client.get("/api/tokens").json
        self.assertNotIn(token, str(listing))  # plaintext list mein nahi
        self.client.post("/api/logout")
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        r = self.client.get("/api/settings", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200)  # token auth kaam karta hai
        r = self.client.get("/api/settings", headers={"Authorization": "Bearer lf_galat"})
        self.assertEqual(r.status_code, 401)
        token_id = listing[0]["id"]
        self.client.delete(f"/api/tokens/{token_id}", headers={"Authorization": f"Bearer {token}"})
        r = self.client.get("/api/settings", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 401)  # revoke ho gaya


class CrmTest(BaseTest):
    def seed_lead(self):
        self.set_fake_keys()
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            self.client.post("/api/find", json={"first_name": "A", "last_name": "B", "domain": "x.com"})

    def test_meta_upsert_and_filter(self):
        self.seed_lead()
        r = self.client.post("/api/leads/meta", json={
            "first_name": "A", "last_name": "B", "domain": "x.com",
            "pipeline": "contacted", "tags": "saas,hot", "notes": "demo call done"})
        self.assertEqual(r.status_code, 200)
        hist = self.client.get("/api/history").json
        self.assertEqual(hist[0]["pipeline"], "contacted")
        self.assertEqual(hist[0]["tags"], "saas,hot")
        self.assertEqual(len(self.client.get("/api/history?pipeline=contacted").json), 1)
        self.assertEqual(len(self.client.get("/api/history?pipeline=replied").json), 0)
        self.assertEqual(len(self.client.get("/api/history?q=hot").json), 1)  # tags search
        stats = self.client.get("/api/stats").json
        self.assertEqual(stats["pipeline_counts"].get("contacted"), 1)
        export = self.client.get("/api/history/export").get_data(as_text=True)
        self.assertIn("contacted", export)

    def test_meta_bad_pipeline(self):
        r = self.client.post("/api/leads/meta", json={
            "first_name": "A", "last_name": "B", "domain": "x.com", "pipeline": "galat"})
        self.assertEqual(r.status_code, 400)


class LinkedInTest(BaseTest):
    def test_linkedin_lookup(self):
        os.environ["REOON_API_KEY"] = "fake"
        os.environ["PROSPEO_API_KEY"] = "fake"
        person = {"email": "Jane@X.com", "first_name": "Jane", "last_name": "Roe", "domain": "https://x.com"}
        with mock.patch.object(linkedin, "LOOKUP", [("prospeo", lambda url: person, "PROSPEO_API_KEY")]), \
             mock.patch.object(lp, "verify", return_value="valid"):
            r = self.client.post("/api/find", json={"linkedin_url": "https://linkedin.com/in/janeroe"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["email"], "jane@x.com")
        self.assertEqual(r.json["source"], "prospeo")
        hist = self.client.get("/api/history").json
        self.assertEqual(hist[0]["first_name"], "Jane")
        self.assertEqual(hist[0]["domain"], "x.com")

    def test_linkedin_requires_key(self):
        r = self.client.post("/api/find", json={"linkedin_url": "https://linkedin.com/in/x"})
        self.assertEqual(r.status_code, 400)

    def test_linkedin_not_found(self):
        os.environ["REOON_API_KEY"] = "fake"
        os.environ["APOLLO_API_KEY"] = "fake"
        with mock.patch.object(linkedin, "LOOKUP", [("apollo", lambda url: None, "APOLLO_API_KEY")]):
            r = self.client.post("/api/find", json={"linkedin_url": "https://linkedin.com/in/x"})
        self.assertEqual(r.json["status"], "not_found")


class OutreachTest(BaseTest):
    def test_push_to_instantly(self):
        self.set_fake_keys()
        os.environ["OUTREACH_API_KEY"] = "k"
        os.environ["OUTREACH_CAMPAIGN"] = "camp1"
        with mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")):
            self.client.post("/api/find", json={"first_name": "A", "last_name": "B", "domain": "x.com"})
        with mock.patch.object(outreach.requests, "post") as post:
            post.return_value.ok = True
            post.return_value.status_code = 200
            r = self.client.post("/api/outreach/push", json={})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["ok"])
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["campaign_id"], "camp1")
        self.assertEqual(body["leads"][0]["email"], "a@x.com")

    def test_push_not_configured(self):
        r = self.client.post("/api/outreach/push", json={})
        self.assertEqual(r.status_code, 400)

    def test_smartlead_payload(self):
        os.environ["OUTREACH_PROVIDER"] = "smartlead"
        os.environ["OUTREACH_API_KEY"] = "k"
        os.environ["OUTREACH_CAMPAIGN"] = "42"
        with mock.patch.object(outreach.requests, "post") as post:
            post.return_value.ok = True
            ok, _ = outreach.push_leads([{"email": "a@x.com", "first_name": "A", "last_name": "B", "domain": "x.com"}])
        self.assertTrue(ok)
        self.assertIn("/campaigns/42/leads", post.call_args.args[0])


class ScheduleTest(BaseTest):
    def test_schedule_crud_and_run_with_sheet_writeback(self):
        self.set_fake_keys()
        r = self.client.post("/api/schedules", json={
            "name": "weekly", "csv_url": "https://example.com/leads.csv",
            "interval_hours": 24, "sheet_id": "sheet123"})
        self.assertEqual(r.status_code, 200)
        sid = r.json["id"]
        self.assertEqual(len(self.client.get("/api/schedules").json), 1)
        csv_text = "first_name,last_name,domain\nA,B,x.com\n"
        with mock.patch.object(webapp.requests, "get") as get, \
             mock.patch.object(lp, "find_email", return_value=("a@x.com", "valid", "hunter")), \
             mock.patch.object(sheets, "append_rows", return_value=(True, "ok")) as append:
            get.return_value.text = csv_text
            get.return_value.raise_for_status = lambda: None
            r = self.client.post(f"/api/schedules/{sid}/run", json={})
            self.assertEqual(r.status_code, 200)
            job = wait_job(self.client, r.json["job_id"])
            self.assertEqual(job["status"], "done")
            time.sleep(0.3)  # on_done callback
            append.assert_called_once()
            self.assertEqual(append.call_args.args[0], "sheet123")
            values = append.call_args.args[1]
            self.assertEqual(values[1][3], "a@x.com")
        self.client.post(f"/api/schedules/{sid}", json={"enabled": False})
        self.assertEqual(self.client.get("/api/schedules").json[0]["enabled"], 0)
        self.client.delete(f"/api/schedules/{sid}")
        self.assertEqual(len(self.client.get("/api/schedules").json), 0)

    def test_schedule_bad_url(self):
        r = self.client.post("/api/schedules", json={"name": "x", "csv_url": "ftp://bad"})
        self.assertEqual(r.status_code, 400)

    def test_scheduler_tick_respects_interval(self):
        self.set_fake_keys()
        r = self.client.post("/api/schedules", json={
            "name": "s", "csv_url": "https://example.com/l.csv", "interval_hours": 24})
        sid = r.json["id"]
        with mock.patch.object(webapp, "run_schedule") as run:
            webapp.scheduler_tick()  # last_run null -> due
            run.assert_called_once_with(sid)
            run.reset_mock()
            conn = webapp.db()
            try:
                from datetime import datetime
                conn.execute("UPDATE schedules SET last_run=? WHERE id=?",
                             (datetime.now().isoformat(timespec="seconds"), sid))
                conn.commit()
            finally:
                conn.close()
            webapp.scheduler_tick()  # abhi chala tha -> due nahi
            run.assert_not_called()


class InfraTest(BaseTest):
    def test_backup_creates_and_prunes(self):
        conn = lp.db()
        conn.close()
        os.environ["BACKUP_KEEP"] = "2"
        os.environ["DATA_DIR"] = tempfile.mkdtemp()
        paths = [backup.run_backup() for _ in range(3)]
        self.assertTrue(os.path.exists(paths[-1]))
        backup_dir = os.path.dirname(paths[-1])
        remaining = [f for f in os.listdir(backup_dir) if f.endswith(".db")]
        self.assertEqual(len(remaining), 2)  # retention prune
        os.environ.pop("BACKUP_KEEP", None)
        os.environ.pop("DATA_DIR", None)

    def test_throttle_enforces_interval(self):
        os.environ["PROVIDER_MIN_INTERVAL"] = "0.15"
        calls = []
        wrapped = throttle._throttled("testprov", lambda: calls.append(time.monotonic()))
        wrapped()
        wrapped()
        self.assertGreaterEqual(calls[1] - calls[0], 0.14)
        os.environ.pop("PROVIDER_MIN_INTERVAL", None)

    def test_parallel_job_completes(self):
        self.set_fake_keys()
        os.environ["PARALLEL_LEADS"] = "3"
        rows = "".join(f"P{i},L{i},d{i}.com\n" for i in range(9)).encode()
        csv_data = b"first_name,last_name,domain\n" + rows
        with mock.patch.object(lp, "find_email", side_effect=lambda conn, f, l, d: (f"{f.lower()}@{d}", "valid", "hunter")):
            r = self.client.post("/api/jobs", data={"file": (io.BytesIO(csv_data), "many.csv")})
            job = wait_job(self.client, r.json["job_id"], timeout=20)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["done"], 9)
        self.assertTrue(all(x["status"] == "valid" for x in job["rows"]))
        os.environ.pop("PARALLEL_LEADS", None)

    def test_sheets_append_with_service_account(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"] = json.dumps({
            "client_email": "bot@project.iam.gserviceaccount.com", "private_key": pem})
        with mock.patch.object(sheets.requests, "post") as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {"access_token": "tok"}
            post.return_value.raise_for_status = lambda: None
            ok, info = sheets.append_rows("sheet1", [["h1"], ["v1"]])
        self.assertTrue(ok)
        self.assertEqual(post.call_count, 2)  # token exchange + append
        self.assertIn("sheet1", post.call_args.args[0])
        os.environ.pop("GOOGLE_SERVICE_ACCOUNT_JSON", None)


class WaterfallTest(unittest.TestCase):
    """Pipeline logic with fake provider functions (PROVIDERS patched)."""

    def setUp(self):
        reset_db()
        for env in webapp.KEY_ENVS:
            os.environ.pop(env, None)
        os.environ["REOON_API_KEY"] = "fake"
        os.environ["HUNTER_API_KEY"] = "fake"
        os.environ["PROSPEO_API_KEY"] = "fake"
        os.environ["HUNTER_LIMIT"] = "5"
        os.environ["PROSPEO_LIMIT"] = "5"
        os.environ["PROVIDER_ORDER"] = "hunter,prospeo"
        self.addCleanup(os.environ.pop, "PROVIDER_ORDER", None)
        self.conn = lp.db()

    def tearDown(self):
        self.conn.close()

    def test_waterfall_fallback_to_second_provider(self):
        providers = [
            ("hunter", lambda f, l, d: "bad@x.com", "HUNTER_API_KEY", 5),
            ("prospeo", lambda f, l, d: "good@x.com", "PROSPEO_API_KEY", 5),
        ]
        with mock.patch.object(lp, "PROVIDERS", providers), \
             mock.patch.object(lp, "verify", side_effect=["invalid", "valid"]):
            email, status, source = lp.find_email(self.conn, "A", "B", "x.com")
        self.assertEqual((email, status, source), ("good@x.com", "valid", "prospeo"))
        used = dict(self.conn.execute("SELECT provider, used FROM quotas"))
        self.assertEqual(used["hunter"], 1)
        self.assertEqual(used["prospeo"], 1)

    def test_waterfall_risky_fallback_and_quota_skip(self):
        os.environ["HUNTER_LIMIT"] = "0"  # exhausted -> skipped
        self.conn = lp.db()  # re-sync limits from env
        providers = [
            ("hunter", lambda f, l, d: "skip@x.com", "HUNTER_API_KEY", 5),
            ("prospeo", lambda f, l, d: "catchall@x.com", "PROSPEO_API_KEY", 5),
        ]
        with mock.patch.object(lp, "PROVIDERS", providers), \
             mock.patch.object(lp, "verify", return_value="catch_all"):
            email, status, source = lp.find_email(self.conn, "A", "B", "x.com")
        self.assertEqual((email, status, source), ("catchall@x.com", "risky", "prospeo"))

    def test_waterfall_not_found(self):
        providers = [("hunter", lambda f, l, d: None, "HUNTER_API_KEY", 5)]
        with mock.patch.object(lp, "PROVIDERS", providers):
            email, status, source = lp.find_email(self.conn, "A", "B", "x.com")
        self.assertEqual((email, status, source), (None, "not_found", None))


class InboundLeadTest(BaseTest):
    def _token(self):
        os.environ["APP_PASSWORD"] = "pw"
        self.client.post("/api/login", json={"password": "pw"})
        token = self.client.post("/api/tokens", json={"name": "n8n"}).json["token"]
        self.client.post("/api/logout")
        return {"Authorization": f"Bearer {token}"}

    def test_requires_auth(self):
        os.environ["APP_PASSWORD"] = "pw"
        r = self.client.post("/api/leads/inbound", json={"email": "a@b.com"})
        self.assertEqual(r.status_code, 401)

    def test_validation(self):
        h = self._token()
        self.assertEqual(self.client.post("/api/leads/inbound", json={}, headers=h).status_code, 400)
        self.assertEqual(self.client.post("/api/leads/inbound", json={"email": "not-an-email"}, headers=h).status_code, 400)
        self.assertEqual(self.client.post("/api/leads/inbound", json={"phone": "123"}, headers=h).status_code, 400)

    def test_email_lead_saved_and_tagged(self):
        h = self._token()
        with mock.patch.object(lp, "verify", return_value="valid"):
            r = self.client.post("/api/leads/inbound", headers=h, json={
                "email": "Priya@SalonGlow.in", "name": "Priya Sharma", "phone": "+91 98765 43210",
                "company": "Salon Glow", "score": 80, "page": "https://zealcoder.in/#work",
                "summary": "Wants Instagram DM automation", "recording_url": "https://clarity.microsoft.com/x"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["created"])
        lead = r.json["lead"]
        self.assertEqual((lead["first_name"], lead["last_name"], lead["domain"]), ("Priya", "Sharma", "salonglow.in"))
        self.assertEqual(lead["status"], "valid")
        self.assertEqual(lead["pipeline"], "interested")
        rows = self.client.get("/api/history?pipeline=interested", headers=h).json
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "priya@salonglow.in")
        self.assertIn("inbound", rows[0]["tags"])
        self.assertIn("score 80", rows[0]["notes"])
        self.assertIn("+919876543210", rows[0]["notes"])
        # second chat from same person: not re-verified, notes stack, not a new lead
        with mock.patch.object(lp, "verify", side_effect=AssertionError("should not verify again")):
            r = self.client.post("/api/leads/inbound", headers=h, json={
                "email": "priya@salonglow.in", "name": "Priya Sharma", "score": 90})
        self.assertFalse(r.json["created"])
        notes = self.client.get("/api/history", headers=h).json[0]["notes"]
        self.assertIn("score 90", notes.splitlines()[0])
        self.assertIn("score 80", notes)

    def test_unverified_without_reoon_is_risky(self):
        h = self._token()
        r = self.client.post("/api/leads/inbound", headers=h, json={"email": "x@gmail.com"})
        self.assertEqual(r.json["lead"]["status"], "risky")
        self.assertEqual(r.json["lead"]["first_name"], "x")

    def test_phone_only_lead(self):
        h = self._token()
        r = self.client.post("/api/leads/inbound", headers=h, json={"phone": "+91 98765-43210", "name": "Ravi"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["lead"]["status"], "phone")
        # keyed by the number, so two people called Ravi never collide
        self.assertEqual(r.json["lead"]["domain"], "phone:919876543210")

    def test_keeps_later_pipeline_stage(self):
        h = self._token()
        self.client.post("/api/leads/inbound", headers=h, json={"email": "a@acme.io", "name": "Ann Lee"})
        self.client.post("/api/leads/meta", headers=h, json={"first_name": "Ann", "last_name": "Lee",
                                                             "domain": "acme.io", "pipeline": "replied"})
        r = self.client.post("/api/leads/inbound", headers=h, json={"email": "a@acme.io", "name": "Ann Lee"})
        self.assertEqual(r.json["lead"]["pipeline"], "replied")


class LeadToolsTest(BaseTest):
    """Delete, score and the live lookup used while typing."""

    def _add(self, first, last, domain, email, status="valid"):
        conn = webapp.db()
        conn.execute("INSERT INTO leads VALUES (?,?,?,?,?,?,?)",
                     (first, last, domain, email, status, "leadocean", "2026-12-01T10:00:00"))
        conn.commit()
        conn.close()

    def test_delete_removes_lead_and_meta(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io")
        self._add("Bob", "Ray", "acme.io", "bob@acme.io")
        self.client.post("/api/leads/meta", json={"first_name": "Ann", "last_name": "Lee",
                                                  "domain": "acme.io", "notes": "call back"})
        r = self.client.post("/api/leads/delete", json={"leads": [
            {"first_name": "Ann", "last_name": "Lee", "domain": "acme.io"}]})
        self.assertEqual(r.json["deleted"], 1)
        rows = self.client.get("/api/history").json
        self.assertEqual([x["first_name"] for x in rows], ["Bob"])
        conn = webapp.db()
        self.assertIsNone(conn.execute("SELECT * FROM lead_meta WHERE first_name='Ann'").fetchone())
        conn.close()
        self.assertEqual(self.client.post("/api/leads/delete", json={"leads": []}).status_code, 400)

    def test_delete_accepts_beacon_text_body(self):
        self._add("Ann", "", "acme.io", "ann@acme.io")
        body = json.dumps({"leads": [{"first_name": "Ann", "last_name": "", "domain": "acme.io"}]})
        r = self.client.post("/api/leads/delete", data=body, content_type="text/plain")
        self.assertEqual(r.json["deleted"], 1)

    def test_auto_score_and_manual_override(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io", "valid")
        row = self.client.get("/api/history").json[0]
        self.assertEqual((row["score"], row["temp"], row["score_auto"]), (40, "warm", True))
        r = self.client.post("/api/leads/meta", json={"first_name": "Ann", "last_name": "Lee",
                                                      "domain": "acme.io", "pipeline": "interested"})
        self.assertEqual((r.json["lead"]["score"], r.json["lead"]["temp"]), (75, "hot"))
        r = self.client.post("/api/leads/meta", json={"first_name": "Ann", "last_name": "Lee",
                                                      "domain": "acme.io", "score": "cold"})
        self.assertEqual((r.json["lead"]["score"], r.json["lead"]["score_auto"]), (20, False))
        # stage stays when only the score changes
        self.assertEqual(r.json["lead"]["pipeline"], "interested")
        self.assertEqual(len(self.client.get("/api/history?temp=cold").json), 1)
        self.assertEqual(len(self.client.get("/api/history?temp=hot").json), 0)
        r = self.client.post("/api/leads/meta", json={"first_name": "Ann", "last_name": "Lee",
                                                      "domain": "acme.io", "score": "auto"})
        self.assertEqual(r.json["lead"]["score"], 75)
        self.assertEqual(self.client.get("/api/stats").json["temp_counts"]["hot"], 1)

    def test_meta_partial_update_keeps_notes(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io")
        key = {"first_name": "Ann", "last_name": "Lee", "domain": "acme.io"}
        self.client.post("/api/leads/meta", json={**key, "notes": "met at expo", "tags": "vip, expo"})
        self.client.post("/api/leads/meta", json={**key, "pipeline": "contacted"})
        row = self.client.get("/api/history").json[0]
        self.assertEqual((row["notes"], row["tags"], row["pipeline"]), ("met at expo", "vip,expo", "contacted"))

    def test_lookup_finds_saved_lead(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io")
        r = self.client.get("/api/leads/lookup?first=ann&last=LEE&domain=https://www.acme.io/")
        self.assertTrue(r.json["found"])
        self.assertEqual(r.json["lead"]["email"], "ann@acme.io")
        self.assertFalse(self.client.get("/api/leads/lookup?first=x&last=y&domain=acme.io").json["found"])
        self.assertFalse(self.client.get("/api/leads/lookup?first=ann&last=lee&domain=acme").json["found"])

    def test_inbound_score_is_stored(self):
        with mock.patch.object(lp, "verify", return_value="valid"):
            self.client.post("/api/leads/inbound", json={"email": "p@glow.in", "name": "Priya S", "score": 30})
        row = self.client.get("/api/history").json[0]
        self.assertEqual((row["score"], row["score_auto"]), (30, False))

    def test_find_uses_saved_lead_whatever_the_case(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io")
        os.environ["LEADOCEAN_API_KEY"] = "fake"
        r = self.client.post("/api/find", json={"first_name": "ann", "last_name": "LEE", "domain": "acme.io"})
        self.assertIn("Already found", r.json["log"])
        self.assertEqual((r.json["first_name"], r.json["email"]), ("Ann", "ann@acme.io"))

    def test_history_limit_and_full_name_search(self):
        self._add("Ann", "Lee", "acme.io", "ann@acme.io")
        self._add("Bob", "Ray", "acme.io", "bob@acme.io")
        self.assertEqual(len(self.client.get("/api/history?limit=1").json), 1)
        self.assertEqual(len(self.client.get("/api/history?q=ann%20lee").json), 1)


class ChannelLeadTest(BaseTest):
    """Leads from the Instagram / WhatsApp app and saved LinkedIn profiles."""

    def test_instagram_dm_then_email_joins_same_lead(self):
        r = self.client.post("/api/leads/inbound", json={
            "channel": "instagram", "instagram": "@Priya.Glow", "instagram_id": "1789", "name": "Priya",
            "text": "hi, price?", "stage": "new"})
        lead = r.json["lead"]
        self.assertEqual((lead["domain"], lead["status"], lead["pipeline"]), ("instagram:priya.glow", "social", ""))
        self.assertIn("instagram", lead["tags"])
        # a second Priya on Instagram is a different lead
        r2 = self.client.post("/api/leads/inbound", json={"channel": "instagram", "instagram": "priya_2", "name": "Priya"})
        self.assertTrue(r2.json["created"])
        # the first Priya later types her email in a DM (only the id is known this time)
        r3 = self.client.post("/api/leads/inbound", json={
            "channel": "instagram", "instagram_id": "1789", "text": "my mail is Priya@SalonGlow.in", "stage": "interested"})
        self.assertFalse(r3.json["created"])
        self.assertEqual((r3.json["lead"]["email"], r3.json["lead"]["status"], r3.json["lead"]["pipeline"]),
                         ("priya@salonglow.in", "risky", "interested"))
        rows = self.client.get("/api/history").json
        self.assertEqual(len(rows), 2)
        mine = [x for x in rows if x["domain"] == "instagram:priya.glow"][0]
        self.assertEqual(mine["channels"][0]["url"], "https://www.instagram.com/priya.glow/")
        self.assertIn("message: my mail is", mine["notes"].splitlines()[0])
        # a "new" stage never moves a lead backwards
        r4 = self.client.post("/api/leads/inbound", json={"channel": "instagram", "instagram": "priya.glow", "stage": "new"})
        self.assertEqual(r4.json["lead"]["pipeline"], "interested")

    def test_whatsapp_lead(self):
        r = self.client.post("/api/leads/inbound", json={"channel": "whatsapp", "whatsapp": "919876543210", "name": "Ravi Kumar"})
        lead = r.json["lead"]
        self.assertEqual((lead["first_name"], lead["domain"], lead["status"]), ("Ravi", "whatsapp:919876543210", "phone"))
        self.assertEqual(lead["channels"][0]["url"], "https://wa.me/919876543210")
        self.assertEqual(len(self.client.get("/api/history?channel=whatsapp").json), 1)
        self.assertEqual(len(self.client.get("/api/history?channel=instagram").json), 0)
        self.assertEqual(self.client.post("/api/leads/inbound", json={"channel": "whatsapp", "whatsapp": "12"}).status_code, 400)

    def test_linkedin_save_then_find_email(self):
        r = self.client.post("/api/leads/inbound", json={
            "channel": "linkedin", "linkedin_url": "https://www.linkedin.com/in/Ann-Lee-123/?trk=x", "name": "Ann Lee",
            "headline": "Founder at Acme", "stage": "new"})
        lead = r.json["lead"]
        self.assertEqual(lead["domain"], "linkedin:in/ann-lee-123")
        self.client.post("/api/leads/meta", json={**{k: lead[k] for k in ("first_name", "last_name", "domain")}, "notes": "met at expo"})
        os.environ["LEADOCEAN_API_KEY"] = "fake"
        person = {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee", "domain": "acme.io"}
        with mock.patch.object(linkedin, "find_by_linkedin", return_value=(person, "valid", "leadocean", ["  - ok"])) as f:
            r = self.client.post("/api/leads/find-email", json={k: lead[k] for k in ("first_name", "last_name", "domain")})
        self.assertEqual(f.call_args.args[1], "https://www.linkedin.com/in/ann-lee-123/")
        self.assertEqual((r.json["email"], r.json["domain"]), ("ann@acme.io", "acme.io"))
        rows = self.client.get("/api/history").json
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["email"], rows[0]["status"], rows[0]["notes"]), ("ann@acme.io", "valid", "met at expo"))
        self.assertEqual(rows[0]["channels"][0]["channel"], "linkedin")
        # saving the same profile again finds the moved lead
        r = self.client.post("/api/leads/inbound", json={"channel": "linkedin", "linkedin_url": "linkedin.com/in/ann-lee-123"})
        self.assertFalse(r.json["created"])
        self.assertEqual(r.json["lead"]["domain"], "acme.io")

    def test_delete_forgets_handles(self):
        r = self.client.post("/api/leads/inbound", json={"channel": "instagram", "instagram": "ravi"})
        lead = r.json["lead"]
        self.client.post("/api/leads/delete", json={"leads": [lead]})
        r = self.client.post("/api/leads/inbound", json={"channel": "instagram", "instagram": "ravi"})
        self.assertTrue(r.json["created"])


class LeadRouterTest(BaseTest):
    """The n8n Lead Router: hot flag, stable lead id, and events for leads saved in this app."""

    def tearDown(self):
        os.environ.pop("LEADS_HOOK_URL", None)

    def test_became_hot_only_once(self):
        r = self.client.post("/api/leads/inbound", json={"channel": "whatsapp", "whatsapp": "919812345678", "name": "Ravi K", "stage": "new"})
        self.assertEqual((r.json["lead"]["temp"], r.json["became_hot"]), ("warm", False))
        self.assertEqual(r.json["lead"]["lead_id"], "whatsapp:919812345678")
        r = self.client.post("/api/leads/inbound", json={"channel": "whatsapp", "whatsapp": "919812345678", "stage": "interested"})
        self.assertEqual((r.json["lead"]["temp"], r.json["became_hot"]), ("hot", True))
        r = self.client.post("/api/leads/inbound", json={"channel": "whatsapp", "whatsapp": "919812345678", "text": "hi again"})
        self.assertFalse(r.json["became_hot"])

    def test_linkedin_save_in_app_tells_the_router_but_token_calls_do_not(self):
        r = self.client.post("/api/settings", json={"leads_hook_url": "ftp://x"})
        self.assertIn(r.status_code, (400, 401))
        os.environ["LEADS_HOOK_URL"] = "https://n8n.example.com/webhook/lead-router-abc"
        with mock.patch.object(webapp.requests, "post") as post:
            self.client.post("/api/leads/inbound", json={"channel": "linkedin", "linkedin_url": "https://linkedin.com/in/ann-lee", "name": "Ann Lee", "stage": "new"})
            time.sleep(0.2)
            self.assertEqual(post.call_count, 1)
            body = post.call_args.kwargs["json"]
            self.assertEqual((body["event"], body["lead"]["lead_id"], body["lead"]["first_name"]), ("lead.inbound", "linkedin:in/ann-lee", "Ann"))
            post.reset_mock()
            self.client.post("/api/leads/inbound", headers={"Authorization": "Bearer lf_x"},
                             json={"channel": "instagram", "instagram": "z.z"})
            time.sleep(0.2)
            self.assertEqual(post.call_count, 0)


class ContactedTest(BaseTest):
    """Zealmail sent an email -> the lead moves to Contacted (New -> Interested -> Contacted -> Replied -> Closed)."""

    def test_chatbot_lead_becomes_contacted_and_keeps_score(self):
        with mock.patch.object(lp, "verify", return_value="valid"):
            r = self.client.post("/api/leads/inbound", json={"email": "Priya@SalonGlow.in", "name": "Priya S"})
        self.assertEqual((r.json["lead"]["pipeline"], r.json["lead"]["score"]), ("interested", 90))
        r = self.client.post("/api/leads/contacted", json={"to": '"Priya S" <priya@salonglow.in>, boss@other.com', "subject": "Your quote"})
        self.assertEqual(r.json["matched"], 1)
        lead = r.json["leads"][0]
        self.assertEqual((lead["pipeline"], lead["score"], lead["temp"]), ("contacted", 90, "hot"))
        self.assertIn("emailed: Your quote", lead["notes"].splitlines()[0])
        self.assertIn("emailed", lead["tags"])
        # a later chat message ("interested") does not move it back
        with mock.patch.object(lp, "verify", return_value="valid"):
            r = self.client.post("/api/leads/inbound", json={"email": "priya@salonglow.in"})
        self.assertEqual(r.json["lead"]["pipeline"], "contacted")

    def test_replied_stays_and_unknown_is_ignored(self):
        conn = webapp.db()
        conn.execute("INSERT INTO leads VALUES ('Ann','Lee','acme.io','ann@acme.io','valid','leadocean','2026-12-01')")
        conn.commit(); conn.close()
        self.client.post("/api/leads/meta", json={"first_name": "Ann", "last_name": "Lee", "domain": "acme.io", "pipeline": "replied"})
        r = self.client.post("/api/leads/contacted", json={"emails": ["ann@acme.io"]})
        self.assertEqual(r.json["leads"][0]["pipeline"], "replied")
        self.assertEqual(self.client.post("/api/leads/contacted", json={"to": "x@nowhere.io"}).json["matched"], 0)
        self.assertEqual(self.client.post("/api/leads/contacted", json={"to": "no email"}).status_code, 400)

    def test_outbound_contacted_is_not_hot(self):
        conn = webapp.db()
        conn.execute("INSERT INTO leads VALUES ('Bob','Ray','acme.io','bob@acme.io','valid','leadocean','2026-12-01')")
        conn.commit(); conn.close()
        lead = self.client.post("/api/leads/contacted", json={"to": "bob@acme.io"}).json["leads"][0]
        self.assertEqual((lead["score"], lead["temp"]), (50, "warm"))


class PlacesTest(BaseTest):
    GOOGLE = {"places": [
        {"id": "ChIJvikram", "displayName": {"text": "Vikram Dental and Orthodontics"},
         "formattedAddress": "Opp. Geeta Mandir, Model Town, Jalandhar", "nationalPhoneNumber": "098725 95725",
         "internationalPhoneNumber": "+91 98725 95725", "websiteUri": "https://www.vikramdental.com/",
         "rating": 5.0, "userRatingCount": 386, "googleMapsUri": "https://maps.google.com/?cid=1",
         "businessStatus": "OPERATIONAL", "primaryTypeDisplayName": {"text": "Dentist"}},
        {"id": "ChIJnosite", "displayName": {"text": "Smile Care"}, "formattedAddress": "Jalandhar",
         "internationalPhoneNumber": "+91 181 222 3333", "websiteUri": "https://www.facebook.com/smilecare",
         "googleMapsUri": "https://maps.google.com/?cid=2"}],
        "nextPageToken": "next1"}

    def fake_post(self, status=200, body=None):
        resp = mock.Mock(status_code=status)
        resp.json.return_value = self.GOOGLE if body is None else body
        return mock.patch("places.requests.post", return_value=resp)

    def test_needs_key(self):
        r = self.client.post("/api/places/search", json={"query": "dentist jalandhar"})
        self.assertEqual(r.status_code, 400)

    def test_search_save_and_dedupe(self):
        os.environ["GOOGLE_PLACES_API_KEY"] = "fake"
        with self.fake_post() as post:
            r = self.client.post("/api/places/search", json={"query": "dental clinic in Jalandhar"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(post.call_args.kwargs["headers"]["X-Goog-Api-Key"], "fake")
        self.assertIn("places.internationalPhoneNumber", post.call_args.kwargs["headers"]["X-Goog-FieldMask"])
        p1, p2 = r.json["places"]
        self.assertEqual((p1["domain"], p1["whatsapp"], p1["reviews"]), ("vikramdental.com", "919872595725", 386))
        self.assertEqual((p2["domain"], p2["whatsapp"]), ("", ""))  # facebook page, landline
        self.assertEqual((r.json["used"], r.json["next_page_token"]), (1, "next1"))

        s = self.client.post("/api/places/save", json={"places": [p1, p2], "tag": "Dental"})
        self.assertEqual((s.json["created"], s.json["skipped"]), (2, 0))
        again = self.client.post("/api/places/save", json={"places": [p1]})
        self.assertEqual((again.json["created"], again.json["skipped"]), (0, 1))

        rows = self.client.get("/api/history?channel=gmaps").json
        self.assertEqual(len(rows), 2)
        vik = next(x for x in rows if x["first_name"].startswith("Vikram"))
        self.assertEqual((vik["domain"], vik["status"], vik["source"], vik["tags"]), ("vikramdental.com", "phone", "gmaps", "gmaps,dental"))
        self.assertEqual({c["channel"] for c in vik["channels"]}, {"gmaps", "whatsapp"})
        self.assertIn("386 reviews", vik["notes"])
        smile = next(x for x in rows if x["first_name"] == "Smile Care")
        self.assertEqual(smile["domain"], "gmaps:ChIJnosite")

        with self.fake_post():
            r2 = self.client.post("/api/places/search", json={"query": "dental clinic in Jalandhar"})
        self.assertTrue(all(p["saved"] for p in r2.json["places"]))

    def test_monthly_limit(self):
        os.environ["GOOGLE_PLACES_API_KEY"] = "fake"
        os.environ["PLACES_LIMIT"] = "1"
        with self.fake_post():
            self.assertEqual(self.client.post("/api/places/search", json={"query": "dentist"}).status_code, 200)
            r = self.client.post("/api/places/search", json={"query": "dentist"})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.client.get("/api/places/usage").json["used"], 1)

    def test_google_error_not_counted(self):
        os.environ["GOOGLE_PLACES_API_KEY"] = "bad"
        with self.fake_post(403, {"error": {"message": "API key not valid."}}):
            r = self.client.post("/api/places/search", json={"query": "dentist"})
        self.assertEqual(r.status_code, 502)
        self.assertIn("API key not valid", r.json["error"])
        self.assertEqual(self.client.get("/api/places/usage").json["used"], 0)

    def test_settings_places(self):
        r = self.client.post("/api/settings", json={"keys": {"GOOGLE_PLACES_API_KEY": "k"}, "places_limit": 500})
        self.assertTrue(r.json["keys"]["GOOGLE_PLACES_API_KEY"])
        self.assertEqual(r.json["places_limit"], 500)


class InstagramTest(BaseTest):
    BD = {"business_discovery": {
        "username": "mansibakestudio", "name": "Chef Mansi", "biography": "Homemade | Eggless | Jalandhar",
        "website": "https://linktr.ee/mansi", "followers_count": 4598, "follows_count": 3, "media_count": 80,
        "profile_picture_url": "https://cdn.example/p.jpg",
        "media": {"data": [{"timestamp": "2026-12-17T10:00:00+0000", "like_count": 120, "comments_count": 4},
                            {"timestamp": "2026-11-01T10:00:00+0000", "like_count": 80, "comments_count": 1}]}}}

    def setUp(self):
        super().setUp()
        for k in ("IG_USER_ID", "IG_GRAPH_TOKEN"):
            os.environ.pop(k, None)

    def fake_get(self, status=200, body=None):
        resp = mock.Mock(status_code=status)
        resp.json.return_value = self.BD if body is None else body
        return mock.patch("instagram.requests.get", return_value=resp)

    def test_parse_handles(self):
        import instagram
        good, bad = instagram.parse_handles(
            "@MansiBakeStudio\nhttps://www.instagram.com/cake.by_riya/?igsh=abc123, mansibakestudio "
            "https://instagram.com/p/XYZ/ handle!")
        self.assertEqual(good, ["mansibakestudio", "cake.by_riya"])
        self.assertIn("handle!", bad)
        self.assertIn("https://instagram.com/p/XYZ/", bad)

    def test_without_api_still_saves(self):
        r = self.client.post("/api/ig/lookup", json={"text": "@mansibakestudio"})
        self.assertEqual(r.status_code, 200)
        p = r.json["profiles"][0]
        self.assertFalse(p["found"])
        self.assertFalse(r.json["configured"])
        s = self.client.post("/api/ig/save", json={"profiles": [p], "tag": "home baker"})
        self.assertEqual(s.json["created"], 1)
        row = self.client.get("/api/history?channel=instagram").json[0]
        self.assertEqual((row["first_name"], row["domain"], row["tags"]), ("mansibakestudio", "instagram:mansibakestudio", "instagram,home-baker"))

    def test_lookup_save_dedupe_and_inbound_match(self):
        os.environ.update(IG_USER_ID="1784", IG_GRAPH_TOKEN="tok")
        with self.fake_get() as get:
            r = self.client.post("/api/ig/lookup", json={"text": "https://www.instagram.com/mansibakestudio/"})
        self.assertIn("business_discovery.username(mansibakestudio)", get.call_args.kwargs["params"]["fields"])
        p = r.json["profiles"][0]
        self.assertEqual((p["found"], p["followers"], p["posts"], p["avg_likes"], p["posts_30d"]), (True, 4598, 80, 100, 1))
        self.assertIsNotNone(p["last_post_days"])
        self.assertEqual(self.client.post("/api/ig/save", json={"profiles": [p], "tag": "home-baker"}).json["created"], 1)
        again = self.client.post("/api/ig/save", json={"profiles": [p]}).json
        self.assertEqual((again["created"], again["skipped"]), (0, 1))
        rows = self.client.get("/api/history?channel=instagram").json
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_name"], "Chef Mansi")
        self.assertIn("followers: 4598", rows[0]["notes"])
        with self.fake_get():
            self.assertTrue(self.client.post("/api/ig/lookup", json={"text": "mansibakestudio"}).json["profiles"][0]["saved"])
        # A DM later from the same account (insta app -> inbound) must land on the same lead.
        inb = self.client.post("/api/leads/inbound", json={"channel": "instagram", "instagram": "mansibakestudio",
                                                           "name": "Mansi", "message": "price?"})
        self.assertEqual(inb.status_code, 200, inb.json)
        rows = self.client.get("/api/history?channel=instagram").json
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["domain"], "instagram:mansibakestudio")

    def test_personal_account_and_bad_token(self):
        os.environ.update(IG_USER_ID="1784", IG_GRAPH_TOKEN="tok")
        with self.fake_get(400, {"error": {"code": 110, "error_subcode": 2207013, "message": "Cannot find User"}}):
            p = self.client.post("/api/ig/lookup", json={"text": "someperson"}).json["profiles"][0]
        self.assertFalse(p["found"])
        self.assertIn("Personal account", p["note"])
        with self.fake_get(400, {"error": {"code": 190, "message": "Session has expired"}}):
            r = self.client.post("/api/ig/lookup", json={"text": "a b"})
        self.assertEqual(r.status_code, 502)
        self.assertIn("expired", r.json["error"])

    def test_limits(self):
        self.assertEqual(self.client.post("/api/ig/lookup", json={"text": ""}).status_code, 400)
        many = " ".join(f"baker{i}" for i in range(31))
        self.assertEqual(self.client.post("/api/ig/lookup", json={"text": many}).status_code, 400)


class OutreachTest(BaseTest):
    def save(self, handles, tag="home-baker"):
        profiles = [{"handle": h, "name": h.title()} for h in handles]
        self.client.post("/api/ig/save", json={"profiles": profiles, "tag": tag})

    def lead(self, h):
        return {"first_name": h.title(), "last_name": "", "domain": f"instagram:{h}"}

    def shift(self, h, col, days):
        import app as webapp
        conn = webapp.db()
        ts = (webapp.datetime.now() - webapp.timedelta(days=days)).isoformat(timespec="seconds")
        conn.execute(f"UPDATE outreach_steps SET {col}=? WHERE domain=?", (ts, f"instagram:{h}"))
        conn.commit(); conn.close()

    def today(self, tag="home-baker"):
        return self.client.get(f"/api/outreach/today?tag={tag}").json

    def test_flow(self):
        os.environ["OUTREACH_DAILY"] = "2"
        self.save(["baker_a", "baker_b", "baker_c"])
        self.save(["dentist_x"], tag="dental")
        t = self.today()
        self.assertEqual([x["handle"] for x in t["warmup"]], ["baker_a", "baker_b"])  # daily cap 2, tag filter
        self.assertEqual(t["stats"]["pool"], 3)
        self.assertEqual(t["warmup"][0]["dm_url"], "https://ig.me/m/baker_a")
        self.assertIn("[naam]", t["templates"]["dm1"])

        self.client.post("/api/outreach/mark", json={"lead": self.lead("baker_a"), "step": "followed"})
        t = self.today()
        self.assertEqual([x["handle"] for x in t["warmup"]], ["baker_b"])  # cap counts today's follows
        self.assertEqual((t["dm"], t["stats"]["waiting_tomorrow"]), ([], 1))  # DM only the next day

        self.shift("baker_a", "followed_at", 1)
        self.assertEqual([x["handle"] for x in self.today()["dm"]], ["baker_a"])
        r = self.client.post("/api/outreach/mark", json={"lead": self.lead("baker_a"), "step": "dm"}).json
        self.assertEqual(r["stage"], "contacted")
        self.assertEqual(self.today()["followup"], [])
        self.shift("baker_a", "dm_at", 3)
        self.assertEqual([x["handle"] for x in self.today()["followup"]], ["baker_a"])
        self.client.post("/api/outreach/mark", json={"lead": self.lead("baker_a"), "step": "followup"})
        self.shift("baker_a", "followup_at", 4)
        self.assertEqual([x["handle"] for x in self.today()["stop"]], ["baker_a"])
        r = self.client.post("/api/outreach/mark", json={"lead": self.lead("baker_a"), "step": "stop"}).json
        self.assertEqual(r["stage"], "closed")
        t = self.today()
        self.assertFalse(any(x["handle"] == "baker_a" for k in ("warmup", "dm", "followup", "stop", "replied") for x in t[k]))
        hist = next(x for x in self.client.get("/api/history?channel=instagram").json if x["domain"] == "instagram:baker_a")
        self.assertEqual(hist["pipeline"], "closed")
        self.assertIn("Outreach stopped", hist["notes"])

    def test_reply_interested_and_undo(self):
        self.save(["baker_b"])
        L = self.lead("baker_b")
        self.client.post("/api/outreach/mark", json={"lead": L, "step": "followed"})
        self.shift("baker_b", "followed_at", 1)
        self.client.post("/api/outreach/mark", json={"lead": L, "step": "dm"})
        self.client.post("/api/outreach/mark", json={"lead": L, "step": "dm", "undo": True})
        self.assertEqual([x["handle"] for x in self.today()["dm"]], ["baker_b"])  # undo puts it back
        self.client.post("/api/outreach/mark", json={"lead": L, "step": "replied"})
        t = self.today()
        self.assertEqual([x["handle"] for x in t["replied"]], ["baker_b"])
        self.assertEqual(t["stats"]["replied_today"], 1)
        self.assertEqual(self.client.post("/api/outreach/mark", json={"lead": L, "step": "interested"}).json["stage"], "interested")
        self.assertEqual(self.today()["replied"], [])

    def test_templates_and_errors(self):
        r = self.client.post("/api/outreach/templates", json={"dm1": "Hi [naam], test"}).json
        self.assertEqual(r["templates"]["dm1"], "Hi [naam], test")
        self.assertEqual(self.today("")["templates"]["dm1"], "Hi [naam], test")
        self.client.post("/api/outreach/templates", json={"dm1": ""})
        self.assertIn("Zealcoder", self.today("")["templates"]["dm1"])
        self.assertEqual(self.client.post("/api/outreach/mark", json={"lead": self.lead("nobody"), "step": "dm"}).status_code, 404)
        self.assertEqual(self.client.post("/api/outreach/mark", json={"lead": self.lead("x"), "step": "hack"}).status_code, 400)

    def test_delete_clears_steps(self):
        self.save(["baker_d"])
        L = self.lead("baker_d")
        self.client.post("/api/outreach/mark", json={"lead": L, "step": "followed"})
        self.client.post("/api/leads/delete", json={"leads": [L]})
        self.save(["baker_d"])
        self.assertEqual([x["handle"] for x in self.today()["warmup"]], ["baker_d"])


class DockerfileTest(unittest.TestCase):
    def test_every_local_module_is_copied(self):
        """A local module missing from the Dockerfile's COPY line crashes the container on start."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        copy = next(l for l in open(os.path.join(root, "Dockerfile")) if l.startswith("COPY app.py"))
        local = {f for f in os.listdir(root) if f.endswith(".py")}
        src = open(os.path.join(root, "app.py")).read()
        needed = {f for f in local if re.search(rf"^(import|from) {f[:-3]}\b", src, re.M)} | {"app.py"}
        missing = sorted(f for f in needed if f not in copy.split())
        self.assertEqual(missing, [], f"add to the Dockerfile COPY line: {missing}")


if __name__ == "__main__":
    unittest.main()