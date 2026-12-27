import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
ENV = {
    "VESTABOARD_API_KEY": "key",
    "VESTABOARD_API_SECRET": "secret",
    "VESTABOARD_SUBSCRIPTION_ID": "sub",
    "SLACK_SIGNING_SECRET": "signing",
    "SLACK_VERIFICATION_TOKEN": "",
    "SLACK_ALLOWED_CHANNELS": "",
    "WEB_SECRET_PATH": "hidden",
    "WEB_FORM_TOKEN": "code",
    "WEB_FORM_TOKEN_REQUIRED": "true",
    "FLASK_SECRET_KEY": "flask",
    "SESSION_COOKIE_SECURE": "true",
    "TRUSTED_PROXY_COUNT": "1",
    "MAX_MESSAGE_LENGTH": "200",
    "RATE_LIMIT_STORAGE_URI": "memory://",
}
os.environ.update(ENV)
sys.path.insert(0, str(ROOT))
import app as bridge  # noqa: E402


class BaseTest(unittest.TestCase):
    def setUp(self):
        bridge.limiter.reset()
        bridge._seen_events.clear()
        self.client = bridge.app.test_client()
        patcher = mock.patch.object(bridge, "post_to_vestaboard")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.drain)

    def drain(self):
        bridge.slack_executor.submit(lambda: None).result(timeout=5)

    def sent(self):
        self.drain()
        return [c.args[0] for c in self.post.call_args_list]


class SlackTest(BaseTest):
    def send(self, body, sig=None, ts=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        ts = ts or str(int(time.time()))
        if sig is None:
            sig = "v0=" + hmac.new(b"signing", b"v0:" + ts.encode() + b":" + raw, hashlib.sha256).hexdigest()
        return self.client.post(
            "/slack/events",
            data=raw,
            content_type="application/json",
            headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig},
        )

    def event(self, text="hi", event_id="E1", **extra):
        return {"event_id": event_id, "event": {"type": "message", "channel": "C1", "text": text, **extra}}

    def test_forwards_message(self):
        self.assertEqual(self.send(self.event()).status_code, 200)
        self.assertEqual(self.sent(), ["hi"])

    def test_retry_is_sent_once(self):
        self.send(self.event())
        self.assertEqual(self.send(self.event()).status_code, 200)
        self.send(self.event("second", "E2"))
        self.assertEqual(self.sent(), ["hi", "second"])

    def test_answers_before_vestaboard_does(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.post.side_effect = lambda m: release.wait(5)
        start = time.monotonic()
        self.assertEqual(self.send(self.event()).status_code, 200)
        self.assertLess(time.monotonic() - start, 2)
        release.set()

    def test_failed_send_does_not_stop_later_messages(self):
        self.post.side_effect = [RuntimeError("down"), None]
        self.send(self.event("a", "E1"))
        self.send(self.event("b", "E2"))
        self.assertEqual(self.sent(), ["a", "b"])

    def test_rejects_bad_requests(self):
        self.assertEqual(self.send(self.event(), sig="v0=bad").status_code, 401)
        self.assertEqual(self.send(self.event(), sig="v0=\xe9").status_code, 401)
        self.assertEqual(self.send(b"\xff", sig="v0=bad").status_code, 401)
        self.assertEqual(self.send(self.event(), ts=str(int(time.time()) - 301)).status_code, 401)
        self.assertEqual(self.sent(), [])

    def test_unexpected_json_shapes(self):
        for body in ([1], {"event": "x"}, {"type": "url_verification"}, b"\xff"):
            self.assertEqual(self.send(body).status_code, 200)

    def test_verification_token_fallback(self):
        with mock.patch.multiple(bridge, SLACK_SIGNING_SECRET="", SLACK_VERIFICATION_TOKEN="tok"):
            self.assertEqual(self.send([1]).status_code, 401)
            self.assertEqual(self.send({"token": "\ud800"}).status_code, 401)
            self.assertEqual(self.send({"token": "tok"}).status_code, 200)

    def test_challenge(self):
        resp = self.send({"type": "url_verification", "challenge": "abc"})
        self.assertEqual(resp.get_data(as_text=True), "abc")

    def test_channel_allowlist(self):
        with mock.patch.object(bridge, "SLACK_ALLOWED_CHANNELS", frozenset({"C2"})):
            self.send(self.event())
            self.send(self.event("ok", "E2", channel="C2"))
        self.assertEqual(self.sent(), ["ok"])

    def test_ignores_bots_and_edits(self):
        self.send(self.event(bot_id="B1"))
        self.send(self.event(subtype="message_changed"))
        self.assertEqual(self.sent(), [])

    def test_markup(self):
        for raw, plain in {
            "a &amp; b &lt;3": "a & b <3",
            "&amp;lt;": "&lt;",
            "<https://x.de|Link> <https://y.de>": "Link https://y.de",
            "<mailto:a@b.de|a@b.de>": "a@b.de",
            "Danke <@U1|max> in <#C1|general>": "Danke @max in #general",
            "Hallo <@U1> du": "Hallo du",
            "<!here> <!subteam^S1|@team>": "@here @team",
        }.items():
            self.assertEqual(bridge.slack_to_plain_text(raw), plain)


class WebFormTest(BaseTest):
    def submit(self, ip="1.1.1.1", **data):
        return self.client.post(
            "/p/hidden/submit", data=data, base_url="https://localhost", headers={"X-Forwarded-For": ip}
        )

    def csrf(self):
        resp = self.client.get("/p/hidden", base_url="https://localhost")
        self.cookie = resp.headers["Set-Cookie"]
        return re.search(r'name="csrf_token" value="([^"]+)"', resp.get_data(as_text=True)).group(1)

    def test_submit(self):
        token = self.csrf()
        self.assertIn("Secure", self.cookie)
        self.assertIn("SameSite=Strict", self.cookie)
        self.assertEqual(self.submit(csrf_token=token, access_token="falsch\xe9", message="x").status_code, 403)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.submit(csrf_token=token, access_token="code", message="Hallo").status_code, 302)
        self.assertEqual(self.sent(), ["Hallo"])

    def test_bad_csrf(self):
        self.csrf()
        self.assertEqual(self.submit(csrf_token="\xe9").status_code, 403)

    def test_rate_limit_is_per_client(self):
        codes = [self.submit().status_code for _ in range(6)]
        self.assertEqual(codes, [403] * 5 + [429])
        self.assertEqual(self.submit(ip="2.2.2.2").status_code, 403)
        # A client-supplied entry must not hide the address appended by the proxy.
        self.assertEqual(self.submit(ip="9.9.9.9, 1.1.1.1").status_code, 429)


class StartupTest(unittest.TestCase):
    def start(self, **env):
        return subprocess.run(
            [sys.executable, "-c", "import app"], cwd=ROOT, env={**os.environ, **env}, capture_output=True, text=True
        )

    def test_config_validation(self):
        self.assertEqual(self.start().returncode, 0)
        for name in ("SLACK_SIGNING_SECRET", "WEB_SECRET_PATH", "WEB_FORM_TOKEN", "FLASK_SECRET_KEY"):
            result = self.start(**{name: "replace_me"})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(name, result.stderr)
        self.assertEqual(self.start(WEB_FORM_TOKEN="replace_me", WEB_FORM_TOKEN_REQUIRED="false").returncode, 0)


if __name__ == "__main__":
    unittest.main()
