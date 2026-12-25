"""Injection-channel tests (stdlib only, no network, no real DSN).

Every DSN here is fake. The channel must fail cleanly on missing /
malformed / unreachable input, must never echo the input value, and
must claim delivery only on HTTP 2xx with a matching returned
event id.
"""
import importlib.util
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "inject_dsn", ROOT / "tools" / "inject_dsn.py")
inj = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = inj  # dataclasses resolve via sys.modules
_spec.loader.exec_module(inj)

FAKE_KEY = "0123456789abcdef0123456789abcdef"
FAKE_DSN = f"https://{FAKE_KEY}@example.invalid/1234567"


def run_cli(argv=(), environ=None, stdin_text="", opener=None):
    out, err = io.StringIO(), io.StringIO()
    rc = inj.main(list(argv), environ={} if environ is None else environ,
                  stdin=io.StringIO(stdin_text), stdout=out, stderr=err,
                  opener=opener)
    return rc, out.getvalue(), err.getvalue()


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self, _n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestInjectDsn(unittest.TestCase):
    def test_missing_dsn_exit_2_nothing_sent(self):
        for argv, env, stdin_text in (
                ((), {}, ""), ((), {"SENTRY_DSN": "  "}, ""),
                (("--stdin",), {}, "\n")):
            rc, out, err = run_cli(argv, env, stdin_text)
            self.assertEqual(rc, 2)
            self.assertIn("no DSN supplied", err)
            self.assertNotIn("delivered=True", out)

    def test_malformed_dsns_exit_3_without_echoing_value(self):
        bad = [
            "not-a-dsn",
            f"ftp://{FAKE_KEY}@example.invalid/1234567",
            f"https://{FAKE_KEY}@example.invalid/abc",
            f"https://{FAKE_KEY}:secretpart@example.invalid/1234567",
            f"https://{FAKE_KEY}@example.invalid/1234567?x=1",
            f'"{FAKE_DSN}"',
            f"https://{FAKE_KEY}@example.invalid/1234 567",
            f"http://{FAKE_KEY}@example.invalid/1234567",  # plaintext
            "https://@example.invalid/1234567",
            # Port 0 would be silently dropped and the default port
            # probed instead -- delivery "proven" to the wrong place.
            f"https://{FAKE_KEY}@example.invalid:0/1234567",
        ]
        for value in bad:
            rc, out, err = run_cli(environ={"SENTRY_DSN": value})
            self.assertEqual(rc, 3, value.split("@")[0][-12:])
            self.assertNotIn(FAKE_KEY, out + err)
            self.assertNotIn("secretpart", out + err)
            self.assertNotIn("delivered=True", out)

    def test_validate_only_sends_nothing(self):
        def opener(request, timeout):
            raise AssertionError("validate-only must not hit network")
        rc, out, _ = run_cli(("--validate-only",),
                             {"SENTRY_DSN": FAKE_DSN}, opener=opener)
        self.assertEqual(rc, 0)
        self.assertIn("format_ok", out)
        self.assertIn("sent=False", out)
        self.assertIn("dsn_tail=…4567", out)  # masked tail only
        self.assertNotIn(FAKE_KEY, out)

    def test_unreachable_is_clean_exit_4_and_sanitized(self):
        def opener(request, timeout):
            # Even if the transport error embeds the DSN, it must not
            # reach the log.
            raise urllib.error.URLError(
                f"failed for {FAKE_DSN} key={FAKE_KEY}")
        rc, out, err = run_cli(environ={"SENTRY_DSN": FAKE_DSN},
                               opener=opener)
        self.assertEqual(rc, 4)
        self.assertIn("delivered=False", out)
        self.assertIn("NOT delivered", err)
        self.assertNotIn(FAKE_KEY, out + err)
        self.assertNotIn("example.invalid", out + err)

    def test_http_error_and_redirect_are_not_delivery(self):
        for code in (302, 401, 429, 500):
            def opener(request, timeout, code=code):
                raise urllib.error.HTTPError(
                    request.full_url, code, "no", {}, io.BytesIO(b"{}"))
            rc, out, _ = run_cli(environ={"SENTRY_DSN": FAKE_DSN},
                                 opener=opener)
            self.assertEqual(rc, 4, code)
            self.assertIn(f"http_status={code}", out)
            self.assertIn("delivered=False", out)

    def test_2xx_without_matching_event_id_is_not_delivery(self):
        for body in (b"{}", b'{"id": "deadbeef"}', b"not json"):
            def opener(request, timeout, body=body):
                return FakeResponse(200, body)
            rc, out, err = run_cli(environ={"SENTRY_DSN": FAKE_DSN},
                                   opener=opener)
            self.assertEqual(rc, 4, body)
            self.assertIn("delivered=False", out)
            self.assertIn("NOT proven", err)

    def test_success_requires_and_reports_matching_event_id(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["auth"] = request.headers.get("X-sentry-auth", "")
            lines = request.data.decode().splitlines()
            seen["envelope_header"] = json.loads(lines[0])
            seen["item_header"] = json.loads(lines[1])
            seen["event"] = json.loads(lines[2])
            return FakeResponse(
                200, json.dumps({"id": seen["event"]["event_id"]}).encode())
        rc, out, _ = run_cli(environ={"SENTRY_DSN": FAKE_DSN},
                             opener=opener)
        self.assertEqual(rc, 0)
        self.assertIn("delivered=True", out)
        self.assertIn("http_status=200", out)
        self.assertIn(f"event_id={seen['event']['event_id']}", out)
        self.assertNotIn(FAKE_KEY, out)
        # Envelope goes to the bare ingest URL (no key in URL), key
        # only in the auth header, environment pinned to the
        # pipeline's default so screenshots/readback line up.
        self.assertEqual(seen["url"],
                         "https://example.invalid/api/1234567/envelope/")
        self.assertIn(f"sentry_key={FAKE_KEY}", seen["auth"])
        self.assertEqual(seen["item_header"]["type"], "event")
        self.assertEqual(seen["event"]["environment"], "challenge")
        self.assertNotIn(FAKE_DSN, json.dumps(seen["envelope_header"]))

    def test_dsn_as_argv_is_rejected_without_echo_and_stdin_junk(self):
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            inj.main([FAKE_DSN], environ={}, stdin=io.StringIO(""),
                     stdout=out, stderr=err)
        self.assertEqual(ctx.exception.code, 2)
        self.assertNotIn(FAKE_KEY, out.getvalue() + err.getvalue())
        rc, out, err = run_cli(("--stdin", "--validate-only"),
                               stdin_text=FAKE_DSN + "\nextra-line\n")
        self.assertEqual(rc, 3)
        self.assertNotIn(FAKE_KEY, out + err)

    def test_stdin_source_wins_over_env_and_path_prefix_parses(self):
        prefixed = f"https://{FAKE_KEY}@example.invalid/sentry/42"
        rc, out, err = run_cli(("--stdin", "--validate-only"),
                               {"SENTRY_DSN": "not-a-dsn"},
                               stdin_text=prefixed + "\n")
        self.assertEqual(rc, 0)
        self.assertIn("source=stdin", out)
        self.assertIn("env ignored", err)
        parsed = inj.parse_dsn(prefixed)
        self.assertEqual(parsed.envelope_url,
                         "https://example.invalid/sentry/api/42/envelope/")
        # Loopback http stays available for a local fake ingest.
        local = inj.parse_dsn(f"http://{FAKE_KEY}@127.0.0.1:9000/7")
        self.assertEqual(local.envelope_url,
                         "http://127.0.0.1:9000/api/7/envelope/")


if __name__ == "__main__":
    unittest.main()
