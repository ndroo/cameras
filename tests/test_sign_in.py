"""Signing in: python -m unittest discover -s tests"""
import os, re, tempfile, threading, time, unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
# set before app.main is imported, so a local .env can't point the tests at real data or real accounts
os.environ.update(DATA_DIR=_tmp, DB_PATH=os.path.join(_tmp, "test.db"), BASE_URL="https://cameras.test",
                  ADMIN_PHONE="", TWILIO_ACCOUNT_SID="", GMAIL_USER="", TPLINK_EMAIL="", BUCKET_NAME="")

from fastapi.testclient import TestClient
from app import db, main, sms

OWNER, STRANGER = "owner@example.com", "nobody@example.com"
HOME, ELSEWHERE = "203.0.113.5", "198.51.100.9"


class SignIn(unittest.TestCase):
    def setUp(self):
        for t in ("people", "otps", "login_fails", "sessions", "kv"):
            db.run(f"DELETE FROM {t}")
        self.owner = db.run("INSERT INTO people(name,phone,email,is_admin,passcode_hash,created) VALUES('Owner','+14165550100',?,1,?,?)",
                            OWNER, sms.hash_passcode("right-passcode"), time.time())
        db.run("INSERT INTO people(name,phone,email,is_admin,created) VALUES('Tenant','+14165550101','tenant@example.com',0,?)", time.time())
        self.sent = []
        p = mock.patch.object(sms, "send_email", lambda to, subject, body, **k: self.sent.append((to, re.search(r"\d{6}", body)[0])))
        p.start(); self.addCleanup(p.stop)
        self.web = TestClient(main.app, base_url="https://cameras.test", follow_redirects=False)

    def post(self, path, ip=HOME, headers=None, **data):
        self.web.cookies.clear()
        return self.web.post(path, data=data, headers={"CF-Connecting-IP": ip, **(headers or {})})

    def ask(self, ident=OWNER, ip=HOME, **data):
        """Ask for a code. Returns the answer and the hidden fields of the page it shows."""
        r = self.post("/login", ip, ident=ident, **data)
        return r, dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', r.text))

    def wrong(self):
        return "000000" if not self.sent or self.sent[-1][1] != "000000" else "111111"

    # ---- the answer doesn't say who has access
    def test_asking_for_a_code_answers_everyone_alike(self):
        def page(ident):
            r, f = self.ask(ident)
            return r.status_code, r.text.replace(ident, "X").replace(f.get("ticket") or "-", "T")
        self.assertEqual(page(OWNER), page(STRANGER))
        self.assertEqual(page(OWNER), page("tenant@example.com"))      # no passcode set
        self.assertEqual({to for to, _ in self.sent}, {OWNER, "tenant@example.com"})

    def test_wrong_code_and_wrong_passcode_answer_everyone_alike(self):
        def answers(ident):
            _, f = self.ask(ident)
            out = []
            for path, d in (("/login/code", {**f, "code": self.wrong()}), ("/login/code", {**f, "passcode": "nope-nope"}),
                            ("/login", {"ident": ident, "passcode": "nope-nope"})):
                r = self.post(path, **{"ident": ident, **d})
                out.append((r.status_code, r.headers.get("location"), r.text.replace(ident, "X").replace(f.get("ticket") or "-", "T")))
            return out
        self.assertEqual(answers(OWNER), answers(STRANGER))

    def test_sending_the_code_does_not_hold_up_the_answer(self):
        """A slow mail server would give away that there was something to send."""
        gate, answered = threading.Event(), []
        with mock.patch.object(sms, "send_email", lambda *a, **k: gate.wait(5)):
            import asyncio
            body = f"ident={OWNER}".encode()
            async def go():
                async def receive():
                    return {"type": "http.request", "body": body, "more_body": False}
                async def send(m):
                    if m["type"] == "http.response.body" and not m.get("more_body"):
                        answered.append(gate.is_set()); gate.set()
                await main.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/login",
                                "raw_path": b"/login", "root_path": "", "scheme": "https", "query_string": b"",
                                "server": ("cameras.test", 443), "client": (HOME, 1),
                                "headers": [(b"host", b"cameras.test"), (b"content-type", b"application/x-www-form-urlencoded"),
                                            (b"content-length", str(len(body)).encode())]}, receive, send)
            t = time.time(); asyncio.run(go())
        self.assertEqual(answered, [False])
        self.assertLess(time.time() - t, 4)

    def test_wrong_passcode_takes_as_long_for_everyone(self):
        import hashlib
        real, calls = hashlib.pbkdf2_hmac, []
        with mock.patch.object(hashlib, "pbkdf2_hmac", lambda *a, **k: calls.append(1) or real(*a, **k)):
            for ident in (OWNER, "tenant@example.com", STRANGER):
                self.post("/login", ident=ident, passcode="nope-nope")
        self.assertEqual(len(calls), 3)

    # ---- signing in still works
    def test_the_code_signs_in(self):
        _, f = self.ask(next="/wall")
        r = self.post("/login/code", **{**f, "code": self.sent[-1][1]})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/wall"))
        self.assertEqual(len(r.cookies["s"]), 43)
        self.assertIn("Max-Age=31536000", r.headers["set-cookie"])

    def test_the_passcode_signs_in_from_both_pages(self):
        self.assertEqual(self.post("/login", ident=OWNER, passcode="right-passcode").status_code, 303)
        _, f = self.ask()
        self.assertEqual(self.post("/login/code", **{**f, "passcode": "right-passcode"}).status_code, 303)

    def test_someone_already_signed_in_stays_signed_in(self):
        db.run("INSERT INTO sessions(token,person_id,created,last_seen,ua) VALUES('old-session',?,?,?,'')", self.owner, time.time(), time.time())
        r = self.web.get("/account", headers={"cookie": "s=old-session"})
        self.assertEqual(r.status_code, 200)

    # ---- limits
    def test_a_code_stops_working_after_five_wrong_tries(self):
        _, f = self.ask()
        for _ in range(5):
            self.post("/login/code", **{**f, "code": self.wrong()})
        self.assertEqual(self.post("/login/code", **{**f, "code": self.sent[-1][1]}).status_code, 200)

    def test_one_address_runs_out_of_tries_whoever_it_tries(self):
        db.run("UPDATE people SET passcode_hash=? WHERE email='tenant@example.com'", sms.hash_passcode("tenant-passcode"))
        for i in range(10):
            self.post("/login", ELSEWHERE, {"X-Forwarded-For": f"10.0.0.{i}"}, ident=f"guess{i}@example.com", passcode="nope-nope")
        r = self.post("/login", ELSEWHERE, ident="tenant@example.com", passcode="tenant-passcode")
        self.assertIn("Too many", r.text)
        self.assertEqual(self.post("/login", HOME, ident="tenant@example.com", passcode="tenant-passcode").status_code, 303)

    def test_signing_in_does_not_wipe_an_address_s_wrong_tries(self):
        for _ in range(9):
            self.post("/login", ident="tenant@example.com", passcode="nope-nope")
        self.assertEqual(self.post("/login", ident=OWNER, passcode="right-passcode").status_code, 303)
        self.post("/login", ident=OWNER, passcode="nope-nope")
        self.assertIn("Too many", self.post("/login", ident=OWNER, passcode="right-passcode").text)

    def test_only_so_many_codes_are_sent(self):
        for _ in range(12):
            r, _f = self.ask(ip=ELSEWHERE)
        self.assertIn("Too many", r.text)
        self.assertLess(len(self.sent), 12)
        before = len(self.sent)
        _, f = self.ask(ip=HOME)                       # the owner, from home, still gets theirs
        self.assertEqual(len(self.sent), before + 1)
        self.assertEqual(self.post("/login/code", **{**f, "code": self.sent[-1][1]}).status_code, 303)

    def test_a_stranger_cannot_lock_the_owner_out(self):
        _, mine = self.ask()
        code = self.sent[-1][1]
        _, theirs = self.ask(ip=ELSEWHERE)             # asking for the owner's code again, then guessing
        for _ in range(15):
            self.post("/login/code", ELSEWHERE, **{**theirs, "code": self.wrong()})
            self.post("/login", ELSEWHERE, ident=OWNER, passcode="nope-nope")
        self.assertEqual(self.post("/login/code", **{**mine, "code": code}).status_code, 303)
        self.assertEqual(self.post("/login", ident=OWNER, passcode="right-passcode").status_code, 303)

    def test_limits_wear_off(self):
        for _ in range(11):
            self.post("/login", ident=OWNER, passcode="nope-nope")
        self.assertIn("Too many", self.post("/login", ident=OWNER, passcode="right-passcode").text)
        real = time.time
        with mock.patch.object(time, "time", lambda: real() + 901):
            self.assertEqual(self.post("/login", ident=OWNER, passcode="right-passcode").status_code, 303)

    def test_tries_at_the_same_moment_all_count(self):
        _, f = self.ask()
        def go():
            TestClient(main.app, base_url="https://cameras.test").post("/login", data={"ident": OWNER, "passcode": "nope-nope"},
                                                                          headers={"CF-Connecting-IP": ELSEWHERE})
        ts = [threading.Thread(target=go) for _ in range(12)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertIn("Too many", self.post("/login", ELSEWHERE, ident=OWNER, passcode="right-passcode").text)

    def test_device_keys_are_limited_by_the_visitor_s_real_address(self):
        # uvicorn turns X-Forwarded-For into the client address before the app sees it; client= stands in for that
        codes = [TestClient(main.app, base_url="https://cameras.test", client=(f"10.0.0.{i}", 1)).get("/device/login", headers={"Authorization": "Bearer " + "x" * 30, "CF-Connecting-IP": ELSEWHERE}).status_code
                 for i in range(9)]
        self.assertEqual(codes, [401] * 8 + [429])
        self.ask(ip=ELSEWHERE)                         # a TV with an old key doesn't use up its home's own tries
        self.assertEqual(self.post("/login", ELSEWHERE, ident=OWNER, passcode="right-passcode").status_code, 303)

    def test_a_device_key_signs_in_and_goes_on(self):
        db.run("INSERT INTO people(name,phone,is_device,view_all,key_hash,created) VALUES('TV','device:x',1,1,?,?)", main._key_hash("k" * 30), time.time())
        for _ in range(12):                            # right keys don't count
            r = self.web.get("/device/login", params={"next": "/wall?tv=1"}, headers={"Authorization": "Bearer " + "k" * 30})
            self.web.cookies.clear()
            self.assertEqual((r.status_code, r.headers["location"]), (303, "/wall?tv=1"))

    # ---- next stays on this site
    def test_next_stays_on_this_site(self):
        cookie = {"cookie": "s=" + self.post("/login", ident=OWNER, passcode="right-passcode").cookies["s"]}
        self.web.cookies.clear()
        for bad in ("//evil.com", "/\\evil.com", "https://evil.com", "\\\\evil.com", "/\t/evil.com", "/\n/evil.com", "javascript:alert(1)", "evil.com", ""):
            self.assertEqual(self.post("/login", ident=OWNER, passcode="right-passcode", next=bad).headers["location"], "/", bad)
            self.assertEqual(self.web.get("/login", params={"next": bad}, headers=cookie).headers["location"], "/", bad)
            db.run("DELETE FROM login_fails")
        self.assertEqual(self.web.get("/login", params={"next": "/cam/3?date=20261201"}, headers=cookie).headers["location"], "/cam/3?date=20261201")

    # ---- changes only come from our own pages
    def test_changes_from_other_sites_are_refused(self):
        db.run("INSERT INTO sessions(token,person_id,created,last_seen,ua) VALUES('t',?,?,?,'')", self.owner, time.time(), time.time())
        def send(method="POST", **h):
            return self.web.request(method, "/account/alert-via", data={"via": "text"},
                                    headers={"cookie": "s=t", **{k.replace("_", "-"): v for k, v in h.items()}}).status_code
        ok = send()                                    # no Origin at all: a script, not a browser
        self.assertNotEqual(ok, 403)
        for h in ({"Origin": "https://cameras.test"}, {"Origin": "https://cameras.test", "Sec_Fetch_Site": "same-origin"},
                  {"Origin": "null", "Sec_Fetch_Site": "same-origin"}, {"Sec_Fetch_Site": "none"}):
            self.assertEqual(send(**h), ok, h)
        for h in ({"Origin": "https://evil.com"}, {"Origin": "null"}, {"Sec_Fetch_Site": "cross-site"},
                  {"Origin": "https://other.cameras.test", "Sec_Fetch_Site": "same-site"}, {"Origin": "https://other.cameras.test"}):
            for m in ("POST", "PUT", "DELETE"):
                self.assertEqual(send(m, **h), 403, (m, h))

    def test_links_from_other_sites_still_open(self):
        self.assertEqual(self.web.get("/login", headers={"Origin": "https://evil.com", "Sec-Fetch-Site": "cross-site"}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
