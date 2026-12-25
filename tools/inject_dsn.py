#!/usr/bin/env python3
"""Secure Sentry DSN injection preflight for #941 (stdlib only).

Reads the DSN from the SENTRY_DSN environment variable, or from stdin
with --stdin. The DSN is NEVER accepted as a command-line argument
(argv lands in shell history and `ps`), never printed (logs carry only
a masked tail: the last 4 characters), and never written to disk.

It validates the DSN format, then sends ONE clearly-labelled test
event straight to the DSN's envelope endpoint and judges delivery
only on hard evidence: an HTTP 2xx whose JSON body returns the same
event id that was sent. Anything else is a clean failure, never a
claim of success. This proves the DSN/ingest path only; the pipeline
run itself must still prove sent_to_sentry=True plus Agents readback
of pipeline-audit-v1/v2 before anything is submitted.

Exit codes: 0 delivered (or --validate-only format OK),
2 DSN missing, 3 DSN malformed, 4 delivery not proven.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

ENVIRONMENT = "challenge"  # must match pipeline_auditor's SENTRY_ENV default
CLIENT = "pipeline-auditor-inject/1.0"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_PUBLIC_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


@dataclass(frozen=True)
class ParsedDsn:
    public_key: str
    host: str
    port: int | None
    scheme: str
    path_prefix: str  # "" or "/prefix" (self-hosted Sentry)
    project_id: str
    tail: str  # masked tail for logs: last 4 digits of project id

    @property
    def envelope_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        if self.port:
            host = f"{host}:{self.port}"
        return (f"{self.scheme}://{host}{self.path_prefix}"
                f"/api/{self.project_id}/envelope/")


class MalformedDsn(ValueError):
    """Message never contains the DSN value or any part of the key."""


def parse_dsn(raw: str) -> ParsedDsn:
    """Strict format check. Raises MalformedDsn with a value-free reason."""
    dsn = raw.strip()
    if not dsn:
        raise MalformedDsn("empty")
    if any(c.isspace() for c in dsn):
        raise MalformedDsn("contains whitespace (copy-paste mangled?)")
    if dsn[0] in "\"'" or dsn[-1] in "\"'":
        raise MalformedDsn("wrapped in quotes; paste the bare value")
    try:
        parts = urllib.parse.urlsplit(dsn)
        port = parts.port  # raises ValueError on a bad port
    except ValueError:
        raise MalformedDsn("not a parseable URL") from None
    if parts.scheme not in ("https", "http"):
        raise MalformedDsn("scheme must be https")
    host = parts.hostname or ""
    if not host:
        raise MalformedDsn("missing host")
    if port == 0:
        # Port 0 is not a connectable endpoint; accepting it would
        # silently drop the port and probe the default one instead,
        # "proving" delivery to an endpoint the DSN never named.
        raise MalformedDsn("port 0 is not a real endpoint")
    if parts.scheme == "http" and host not in _LOOPBACK:
        # A real DSN over plaintext http would leak the key on the wire.
        raise MalformedDsn("http is only allowed for loopback; use https")
    if parts.password:
        raise MalformedDsn("contains a password/secret part; "
                           "modern DSNs carry only the public key")
    public_key = urllib.parse.unquote(parts.username or "")
    if not _PUBLIC_KEY_RE.match(public_key):
        raise MalformedDsn("missing or implausible public key")
    if parts.query or parts.fragment:
        raise MalformedDsn("query/fragment present; not a bare DSN")
    segments = [s for s in parts.path.split("/") if s]
    if not segments or not segments[-1].isdigit():
        raise MalformedDsn("path must end with the numeric project id")
    prefix = "/" + "/".join(segments[:-1]) if len(segments) > 1 else ""
    return ParsedDsn(public_key=public_key, host=host, port=port,
                     scheme=parts.scheme, path_prefix=prefix,
                     project_id=segments[-1],
                     tail="…" + segments[-1][-4:])


def _sanitize(text: str, secrets: tuple[str, ...]) -> str:
    """Strip anything secret-shaped out of a message before printing."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    # Belt and braces: logs carry only the masked tail, so any URL
    # (host and project id included) is dropped whole.
    return re.sub(r"https?://\S+", "<url>", text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx is not delivery; surface it as HTTPError


def _default_opener(request, timeout):
    opener = urllib.request.build_opener(_NoRedirect())
    return opener.open(request, timeout=timeout)


@dataclass
class DeliveryResult:
    delivered: bool
    http_status: int | None
    event_id: str
    detail: str


def send_test_event(parsed: ParsedDsn, timeout: float = 10.0,
                    opener=None) -> DeliveryResult:
    """Send one test event; delivered only on 2xx + matching event id."""
    event_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    event = {
        "event_id": event_id,
        "timestamp": now,
        "platform": "python",
        "level": "info",
        "logger": "pipeline-auditor-inject-check",
        "environment": ENVIRONMENT,
        "message": {"formatted":
                    "PipelineSilentFailureAuditor DSN injection "
                    "preflight test event (not an audit run)"},
        "tags": {"injection_check": "true", "challenge": "sentry-941"},
    }
    payload = json.dumps(event).encode("utf-8")
    envelope = b"\n".join([
        json.dumps({"event_id": event_id, "sent_at": now}).encode(),
        json.dumps({"type": "event", "length": len(payload)}).encode(),
        payload,
    ]) + b"\n"
    request = urllib.request.Request(
        parsed.envelope_url, data=envelope, method="POST",
        headers={
            "Content-Type": "application/x-sentry-envelope",
            "X-Sentry-Auth": (f"Sentry sentry_version=7, "
                              f"sentry_client={CLIENT}, "
                              f"sentry_key={parsed.public_key}"),
            "User-Agent": CLIENT,
        })
    open_fn = opener or _default_opener
    secrets = (parsed.public_key, parsed.host)
    try:
        with open_fn(request, timeout=timeout) as response:
            status = response.status
            body = response.read(65536)
    except urllib.error.HTTPError as exc:
        # Includes 3xx (redirects refused) and 4xx/5xx: not delivered.
        try:
            exc.read(65536)
        except Exception:
            pass
        return DeliveryResult(False, exc.code, event_id,
                              f"HTTP {exc.code} from ingest")
    except Exception as exc:  # DNS, TLS, timeout, refused: not delivered
        detail = _sanitize(f"{type(exc).__name__}: {exc}", secrets)
        return DeliveryResult(False, None, event_id, detail[:200])
    if not 200 <= status < 300:
        return DeliveryResult(False, status, event_id,
                              f"HTTP {status} from ingest")
    try:
        returned = json.loads(body.decode("utf-8", "replace")).get("id", "")
    except (ValueError, AttributeError):
        returned = ""
    if str(returned).replace("-", "").lower() != event_id:
        return DeliveryResult(
            False, status, event_id,
            "HTTP 2xx but response event id missing/mismatched; "
            "delivery NOT proven")
    return DeliveryResult(True, status, event_id, "ingest accepted event")


def _timeout(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number")
    if not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise argparse.ArgumentTypeError("timeout must be in (0, 30]")
    return timeout


def main(argv=None, environ=None, stdin=None, stdout=None, stderr=None,
         opener=None) -> int:
    environ = os.environ if environ is None else environ
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    class _Parser(argparse.ArgumentParser):
        def error(self, message):
            # argparse normally echoes the offending argument; if
            # someone mistakenly passes the DSN as argv, that would
            # print the full value. Never echo argument text.
            self.print_usage(stderr)
            print("ERROR: bad arguments (not echoed; the DSN must "
                  "never be passed as argv)", file=stderr)
            raise SystemExit(2)

    ap = _Parser(
        description="Sentry DSN injection preflight. DSN comes from "
                    "SENTRY_DSN or --stdin, never from argv, and is "
                    "never printed or written to disk.")
    ap.add_argument("--stdin", action="store_true",
                    help="read the DSN from stdin (one line) instead "
                         "of the SENTRY_DSN environment variable")
    ap.add_argument("--validate-only", action="store_true",
                    help="check DSN format only; send nothing")
    ap.add_argument("--timeout", type=_timeout, default=10.0,
                    help="ingest timeout seconds, (0, 30], default 10")
    args = ap.parse_args(argv)

    if args.stdin:
        # Read all of stdin: trailing junk lines are a mangled paste,
        # not something to silently ignore (parse_dsn rejects the
        # internal whitespace).
        raw = stdin.read()
        source = "stdin"
        if environ.get("SENTRY_DSN", "").strip():
            print("note: --stdin given; SENTRY_DSN env ignored",
                  file=stderr)
    else:
        raw = environ.get("SENTRY_DSN", "")
        source = "env:SENTRY_DSN"
    if not raw or not raw.strip():
        print(f"ERROR: no DSN supplied via {source}. Nothing sent. "
              "Re-copy it from Project Settings -> Client Keys (DSN) "
              "into the environment or stdin; never paste it into "
              "chat, files, or argv.", file=stderr)
        return 2
    try:
        parsed = parse_dsn(raw)
    except MalformedDsn as exc:
        print(f"ERROR: DSN from {source} is malformed ({exc}; value "
              "not printed). Nothing sent.", file=stderr)
        return 3
    finally:
        raw = ""  # drop our reference as early as possible

    if args.validate_only:
        print(f"format_ok source={source} dsn_tail={parsed.tail} "
              f"environment={ENVIRONMENT} sent=False", file=stdout)
        return 0
    result = send_test_event(parsed, timeout=args.timeout, opener=opener)
    print(f"source={source} dsn_tail={parsed.tail} "
          f"environment={ENVIRONMENT} http_status={result.http_status} "
          f"event_id={result.event_id} delivered={result.delivered}",
          file=stdout)
    if not result.delivered:
        print(f"ERROR: test event NOT delivered ({result.detail}). "
              "Do not run the pipeline or claim sent; check the DSN "
              "copy and network, then retry.", file=stderr)
        return 4
    print("OK: DSN ingest proven by matching event id. This is only "
          "the preflight; the pipeline run must still show "
          "sent_to_sentry=True and Agents readback of "
          "pipeline-audit-v1/v2.", file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
