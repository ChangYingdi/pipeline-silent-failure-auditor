#!/usr/bin/env python3
"""
PipelineSilentFailureAuditor — a bounty-pipeline audit agent traced with
Sentry Agent Tracing (manual gen_ai spans, sentry-sdk 3.x).

Angle (distinct from a brief/scout agent): this agent does not *find* work,
it audits work that already claims to be done. Its whole job is catching
*silent* failures — runs that report green while nothing actually landed:

  1. status == "submitted" but no evidence (gate-check / RECHECK / readback)
  2. a deadline with no timezone silently assumed to be UTC (8h shift)
  3. a tool error swallowed into an empty list ("no new bounties today")
  4. the same brief re-summarized every run (wasted tokens, no cache)

Two modes run over the same fixture so the traces are directly comparable:
  --mode v1   naive loop: trusts status fields, swallows tool errors,
              assumes UTC, no summary cache. Reports "all green".
  --mode v2   fixed loop: evidence gate, explicit tz, errors surfaced +
              one retry, content-hash summary cache. Flags every failure.

Tracing:
  * If SENTRY_DSN is set, spans go to real Sentry Agent Tracing.
  * If not, a local capture transport records the exact envelopes the SDK
    would send (real SDK serialization, zero network) and writes them to
    traces/. Nothing is claimed to have reached Sentry in that case.
  * The "model" is a deterministic local planner (MockModel) unless a real
    provider is wired in; token counts are estimated from text length and
    labelled as such in every span (gen_ai.request.model=mock-planner-v1).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

AGENT_NAME = "PipelineSilentFailureAuditor"
MODEL_NAME = "mock-planner-v1"  # deterministic local planner, NOT a hosted LLM
SYSTEM_INSTRUCTIONS = (
    "Audit work that claims to be done. Never trust a status field without "
    "evidence, never guess a missing timezone, never swallow a tool error "
    "into an empty result, and never pay twice to summarize the same brief."
)
TOOL_DESCRIPTIONS = {
    "scan_queue": "List tasks from one pipeline source; raises ToolError when the source is down.",
    "check_evidence": "Return the evidence triple (gate-check, review file, platform readback) for a task.",
    "parse_deadline": "Convert a task deadline to UTC; v2 flags missing/unknown timezones instead of guessing.",
}
TOOL_DEFINITIONS = json.dumps([
    {"type": "function", "function": {"name": name, "description": desc}}
    for name, desc in TOOL_DESCRIPTIONS.items()
])
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


# --------------------------------------------------------------------------
# Fixture: a synthetic bounty-pipeline queue. Shapes mirror real failure
# patterns (status-without-evidence, tz-less deadlines, a dead source);
# every name/number here is invented for the demo.
# --------------------------------------------------------------------------
def load_fixture() -> dict:
    return json.loads((HERE / "fixture_queue.json").read_text(encoding="utf-8"))


class ToolError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Tools (the agent's hands). Each returns data or raises ToolError.
# --------------------------------------------------------------------------
def tool_scan_queue(fixture: dict, source: str, attempt: int) -> list[dict]:
    """Scan one source. `board_api` is down on attempt 1, back on attempt 2."""
    source = source.strip() if isinstance(source, str) else source
    if source == "board_api" and attempt == 1:
        raise ToolError("board_api 503 Service Unavailable (simulated outage)")
    tasks = fixture.get("tasks", []) if isinstance(fixture, dict) else []
    if not isinstance(tasks, list):
        return []
    # Non-dict entries are malformed queue rows, not a reason to crash
    # the whole audit (the silent failure this agent exists to catch).
    return [t for t in tasks
            if isinstance(t, dict)
            and isinstance(t.get("source"), str)
            and t["source"].strip() == source]


def tool_check_evidence(task: dict) -> dict:
    ev = task.get("evidence", {})
    if not isinstance(ev, dict):
        # Malformed evidence is no evidence; it must not crash the audit.
        ev = {}
    # Only a literal True is evidence. Truthy stand-ins ("false", "no",
    # "0", 0.5) must not pass the gate: bool("false") is True, which
    # would wave through exactly the done-without-evidence tasks the
    # gate exists to flag.
    return {
        "gate_check_pass": ev.get("gate_check_pass") is True,
        "recheck_file": ev.get("recheck_file") is True,
        "platform_readback": ev.get("platform_readback") is True,
    }


_DONE_WORDS = {"submitted", "resubmitted", "done", "completed", "complete", "finished",
               "success", "succeeded", "passed", "shipped", "delivered",
               "published", "deployed"}
_DONE_PHRASES_ZH = ("已提交", "已完成", "已交", "提交成功", "提交完成",
                   "提交完毕", "完成了", "已办结", "已发布", "已上线")
_NEGATIONS = ("not ", "never ", "no longer", "n't ", "未", "尚未", "待")


def _claims_done(status) -> bool:
    """Does this status claim the work is done? Exact-match dodges were
    the bug: "successfully submitted", "done \u2705", "complete:" and
    "\u5df2\u63d0\u4ea4" all claim done. Negations only negate what follows
    them in the same clause: "not submitted" / "\u672a\u63d0\u4ea4" must not
    trip the gate, but "submitted, not yet approved" and
    "\u5df2\u63d0\u4ea4\uff0c\u672a\u5ba1\u6838" claim done first and must not dodge it
    (a global negation guard let exactly those through)."""
    if not isinstance(status, str):
        return False
    text = status.strip().lower()
    if not text:
        return False
    for clause in re.split(r"[,;:\u3001\uff0c\uff1b\uff1a|/]", text):
        clause = clause.strip()
        if not clause:
            continue
        done_at = [clause.find(ph) for ph in _DONE_PHRASES_ZH
                   if ph in clause]
        if clause == "完成":
            done_at.append(0)
        # "完成度100%" / "已100%完成" claim done without containing
        # any done phrase verbatim; 50% must not trip the gate.
        pct = re.search(r"100\s*%|百分之百", clause)
        if pct and ("完成" in clause or "complete" in clause):
            done_at.append(min(pct.start(), clause.find("完成")
                               if "完成" in clause else pct.start()))
        done_at += [m.start() for m in re.finditer(r"[a-z]+", clause)
                    if m.group() in _DONE_WORDS]
        if not done_at:
            continue
        neg_at = [clause.find(n) for n in _NEGATIONS if n in clause]
        if not any(n < min(done_at) for n in neg_at):
            return True
    return False


try:
    from zoneinfo import available_timezones as _available_timezones
    _IANA_BY_LOWER = {z.lower(): z for z in _available_timezones()}
except Exception:  # pragma: no cover - tzdata missing
    _IANA_BY_LOWER = {}


def _parse_utc_offset(name: str):
    """Explicit offsets are unambiguous: +08:00, +0800, +08, UTC+8,
    UTC+08:00. Return tzinfo or None. (Flagging these as "unknown"
    was a false alarm; guessing UTC over them in v1 was an 8h error.)"""
    # "GMT+2" is as unambiguous as "UTC+2"; flagging/guessing over it
    # was a false alarm in v2 and an offset error in v1.
    body = name[3:] if name.startswith(("UTC", "GMT")) else name
    if len(body) < 2 or body[0] not in "+-":
        return None
    sign = 1 if body[0] == "+" else -1
    rest = body[1:]
    if ":" in rest:
        # "+8:30" / "UTC+5:30" are as unambiguous as "+08:30"; a
        # single-digit hour must not fall through to unknown/guessed.
        hpart, _, mpart = rest.partition(":")
        if not (hpart.isdigit() and len(hpart) <= 2
                and mpart.isdigit() and len(mpart) == 2):
            return None
        hours, minutes = int(hpart), int(mpart)
    elif rest.isdigit() and len(rest) in (1, 2, 4):
        hours = int(rest[:2]) if len(rest) == 4 else int(rest)
        minutes = int(rest[2:]) if len(rest) == 4 else 0
    else:
        return None
    total = sign * (hours * 60 + minutes)
    # Real zone offsets run -12:00..+14:00; "+14:30" is a typo to flag,
    # not an offset to silently accept.
    if minutes > 59 or total < -12 * 60 or total > 14 * 60:
        return None
    return timezone(timedelta(minutes=total))


def tool_parse_deadline(task: dict, mode: str) -> dict:
    """Return deadline in UTC. v1 silently assumes UTC when the timezone is
    missing or unrecognized; v2 refuses to guess and flags the task instead.
    Neither mode may crash on malformed input: one bad task killing the whole
    audit would be exactly the silent failure this agent exists to catch.
    Abbreviations use fixed offsets (CST = China Standard Time, UTC+8, in
    this fixture); IANA names (Asia/Shanghai, America/New_York, ...) go
    through zoneinfo so DST is handled by the tz database, not by a guess."""
    raw = task.get("deadline")         # e.g. "2026-12-28 15:59"
    tz_name = task.get("deadline_tz")  # may be None  <-- the silent failure
    if isinstance(raw, str):
        raw = raw.strip()  # padding is not an unparseable deadline
        # An offset embedded in the deadline itself ("...T15:59+08:00",
        # "...T15:59Z") is an unambiguous instant, not an unparseable
        # deadline to flag (or, in v1, a UTC guess over a stated offset).
        try:
            aware = datetime.fromisoformat(
                raw.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            aware = None
        if aware is not None and aware.tzinfo is not None:
            offset = aware.utcoffset()
            # Embedded offsets get the same range check as the tz
            # field: "+15:00" is a typo to flag, not an instant to
            # silently accept just because it rode inside the string.
            if offset < timedelta(hours=-12) or offset > timedelta(hours=14):
                return {"utc": None, "assumed_tz": None,
                        "tz_guessed": False, "flagged": True,
                        "kind": "deadline_offset_out_of_range",
                        "reason": f"deadline {raw!r} has out-of-range "
                                  f"UTC offset {aware.strftime('%z')}"}
            try:
                utc_iso = aware.astimezone(timezone.utc).isoformat()
            except OverflowError:
                # 9999-12-31T23:59-08:00 / 0001-01-01T00:30+14:00 are
                # representable wall times whose UTC instant is not;
                # crashing here kills the whole audit silently.
                return {"utc": None, "assumed_tz": None,
                        "tz_guessed": False, "flagged": True,
                        "kind": "deadline_out_of_range",
                        "reason": f"deadline {raw!r} UTC instant is "
                                  f"out of representable range"}
            return {"utc": utc_iso,
                    "assumed_tz": aware.strftime("%z"), "tz_guessed": False,
                    "flagged": False}
    naive = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            naive = datetime.strptime(raw, fmt)
            break
        except (TypeError, ValueError):
            continue
    if naive is None:
        return {"utc": None, "assumed_tz": None, "tz_guessed": False,
                "flagged": True,
                "reason": f"deadline {raw!r} is missing or not ISO 'YYYY-MM-DD HH:MM'"}
    offsets = {"UTC": 0, "GMT": 0, "CST": 8, "PST": -8, "PDT": -7,
               "EST": -5, "EDT": -4}
    tzinfo = None
    if isinstance(tz_name, str) and tz_name.strip():
        name = tz_name.strip()
        upper = name.upper()
        if upper in offsets:
            tzinfo = timezone(timedelta(hours=offsets[upper]))
        elif upper == "Z":
            tzinfo = timezone.utc
        else:
            tzinfo = _parse_utc_offset(upper)
            if tzinfo is None:
                try:
                    tzinfo = ZoneInfo(name)
                except (ZoneInfoNotFoundError, ValueError):
                    # IANA names are case-sensitive in zoneinfo; a
                    # lower-cased "asia/shanghai" is unambiguous, not
                    # an unknown timezone worth flagging/guessing over.
                    canonical = _IANA_BY_LOWER.get(name.lower())
                    if canonical is not None:
                        tzinfo = ZoneInfo(canonical)
    if tzinfo is None:
        reason = ("deadline has no timezone" if not tz_name
                  else f"unknown timezone {tz_name!r}")
        if mode == "v1":
            # BUG (intentional, v1): guess UTC, say nothing.
            return {"utc": naive.replace(tzinfo=timezone.utc).isoformat(),
                    "assumed_tz": "UTC", "tz_guessed": True, "flagged": False,
                    "reason": reason + "; v1 guessed UTC"}
        return {"utc": None, "assumed_tz": None, "tz_guessed": False,
                "flagged": True, "reason": reason + "; refusing to guess"}
    if isinstance(tzinfo, ZoneInfo):
        # A wall time inside a DST spring-forward gap does not exist,
        # and one in the fall-back overlap happens twice. zoneinfo
        # silently maps both to fold=0; that guess is the silent
        # failure, so v2 flags it and v1's guess is labelled.
        fold0 = naive.replace(tzinfo=tzinfo, fold=0)
        fold1 = naive.replace(tzinfo=tzinfo, fold=1)
        if fold0.utcoffset() != fold1.utcoffset():
            def _round_trips(aware):
                try:
                    back = aware.astimezone(timezone.utc).astimezone(tzinfo)
                except OverflowError:
                    return False
                return back.replace(tzinfo=None) == naive
            if _round_trips(fold0) and _round_trips(fold1):
                kind, what = "tz_dst_ambiguous_flagged", "is ambiguous"
            else:
                kind, what = "tz_dst_gap_flagged", "does not exist"
            reason = (f"deadline {raw!r} {what} in {tz_name!r} "
                      f"(DST transition)")
            if mode == "v1":
                try:
                    guessed = fold0.astimezone(timezone.utc).isoformat()
                except OverflowError:
                    guessed = None
                if guessed is not None:
                    return {"utc": guessed,
                            "assumed_tz": tz_name, "tz_guessed": True,
                            "flagged": False, "kind": "tz_dst_guessed",
                            "reason": reason + "; v1 guessed fold=0"}
                return {"utc": None, "assumed_tz": None,
                        "tz_guessed": False, "flagged": True,
                        "kind": "deadline_out_of_range",
                        "reason": reason + "; UTC instant out of range"}
            return {"utc": None, "assumed_tz": None, "tz_guessed": False,
                    "flagged": True, "kind": kind,
                    "reason": reason + "; refusing to guess"}
    try:
        utc = naive.replace(tzinfo=tzinfo).astimezone(timezone.utc)
    except OverflowError:
        # Year-9999/0001 wall times at extreme offsets have no
        # representable UTC instant; flag, never crash the audit.
        return {"utc": None, "assumed_tz": None, "tz_guessed": False,
                "flagged": True, "kind": "deadline_out_of_range",
                "reason": f"deadline {raw!r} in {tz_name!r} has a UTC "
                          f"instant out of representable range"}
    return {"utc": utc.isoformat(), "assumed_tz": tz_name,
            "tz_guessed": False, "flagged": False}


# --------------------------------------------------------------------------
# Model (the agent's head). Deterministic local planner; token counts are
# length-based estimates, labelled mock in spans and in the report.
# --------------------------------------------------------------------------
@dataclass
class ModelReply:
    text: str
    input_tokens: int
    output_tokens: int


class MockModel:
    name = MODEL_NAME

    def plan(self, prompt: str) -> ModelReply:
        time.sleep(0.002)  # make span durations non-zero and honest-ish
        text = "plan: scan sources, verify evidence, parse deadlines, summarize"
        return ModelReply(text, max(1, len(prompt) // 4), max(1, len(text) // 4))

    def summarize(self, brief: str) -> ModelReply:
        time.sleep(0.002)
        text = "summary: " + brief[:80]
        return ModelReply(text, max(1, len(brief) // 4), max(1, len(text) // 4))


# --------------------------------------------------------------------------
# Tracing layer: real Sentry if DSN present, else local envelope capture.
# --------------------------------------------------------------------------
@dataclass
class LocalCapture:
    envelopes: list = field(default_factory=list)

    def transport(self):
        from sentry_sdk.transport import Transport

        outer = self

        class CaptureTransport(Transport):
            def capture_envelope(self, envelope):  # no network, ever
                outer.envelopes.append(envelope)

            def flush(self, timeout, callback=None):
                pass

            def kill(self):
                pass

        return CaptureTransport()

    def span_items(self) -> list[dict]:
        items: list[dict] = []
        for env in self.envelopes:
            for item in env.items:
                if item.type == "span":
                    payload = item.payload.json
                    items.extend(payload.get("items", []))
        return items


def delivery_verdict(submitted: int, delivered: int, failed: int,
                     flush_pending: int) -> bool:
    """True only with positive delivery evidence: at least one span
    envelope submitted, every submitted span envelope got an HTTP 2xx,
    none failed, and flush left nothing pending. A DSN being set, or
    flush() merely returning, is NOT evidence anything arrived."""
    return (submitted > 0 and delivered == submitted and failed == 0
            and flush_pending == 0)


def _tracking_transport_class():
    from sentry_sdk.transport import EndpointType, HttpTransport

    class DeliveryTrackingTransport(HttpTransport):
        """Real HTTP transport that records per-envelope delivery proof.

        sentry-sdk's flush() returns None and swallows send errors into
        client reports, so without this a wrong/unreachable DSN still
        looks like success. We count span envelopes and the HTTP status
        each one actually got."""

        def __init__(self, options):
            super().__init__(options)
            self._lock = threading.Lock()
            self.submitted = 0
            self.delivered = 0
            self.failed = 0
            self.http_statuses: list[int] = []
            self._last_status: int | None = None

        def _request(self, method, endpoint_type, body, headers):
            try:
                response = super()._request(method, endpoint_type, body,
                                            headers)
            except Exception:
                if endpoint_type == EndpointType.ENVELOPE:
                    self._last_status = None
                raise
            if endpoint_type == EndpointType.ENVELOPE:
                self._last_status = response.status
            return response

        def capture_envelope(self, envelope):
            # Count at capture time, not send time: an envelope the
            # SDK drops on a full queue never reaches _send_envelope,
            # and counting only there would let delivery_verdict
            # claim True over spans that never left the process.
            if any(item.type == "span" for item in envelope.items):
                with self._lock:
                    self.submitted += 1
            return super().capture_envelope(envelope)

        def _send_envelope(self, envelope):
            has_span = any(item.type == "span" for item in envelope.items)
            if not has_span:
                return super()._send_envelope(envelope)
            self._last_status = None
            try:
                super()._send_envelope(envelope)
            except Exception:
                with self._lock:
                    self.failed += 1
                raise
            with self._lock:
                if self._last_status is not None:
                    self.http_statuses.append(self._last_status)
                if self._last_status is not None and 200 <= self._last_status < 300:
                    self.delivered += 1
                else:
                    # No request made (rate-limit drop in _prepare) or
                    # non-2xx: not delivered, whatever flush() said.
                    self.failed += 1

        def evidence(self, flush_pending: int) -> dict:
            with self._lock:
                return {"submitted_span_envelopes": self.submitted,
                        "delivered_span_envelopes": self.delivered,
                        "failed_span_envelopes": self.failed,
                        "http_statuses": list(self.http_statuses),
                        "flush_pending": flush_pending}

    return DeliveryTrackingTransport


def init_tracing() -> tuple[bool, LocalCapture | None]:
    """Returns (dsn_present, capture). dsn_present is NOT delivery proof;
    sent_to_sentry is decided in main() from flush + transport evidence.
    No DSN -> local capture only."""
    import sentry_sdk

    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if dsn:
        try:
            # Environment is pinned, not inherited: a stray SENTRY_ENV
            # in the shell must not file the challenge runs under
            # another environment than the screenshots/readback check
            # (inject_dsn.py's preflight event is pinned the same way).
            sentry_sdk.init(dsn=dsn, traces_sample_rate=1.0,
                            transport=_tracking_transport_class(),
                            environment="challenge")
        except Exception:
            # A copy-paste-mangled DSN must fail as "delivery not
            # proven" (exit 3 in main), not a traceback -- and the
            # DSN value must never be echoed into logs or reports.
            raise ValueError("SENTRY_DSN is set but malformed") from None
        return True, None
    capture = LocalCapture()
    # Placeholder DSN + capture transport: real SDK serialization, the
    # envelope never leaves this machine. example.invalid cannot resolve.
    sentry_sdk.init(dsn="https://public@example.invalid/1",
                    traces_sample_rate=1.0, transport=capture.transport(),
                    environment="local-capture-no-dsn")
    return False, capture


def span(name: str, op: str, attrs: dict):
    import sentry_sdk

    base = {"sentry.op": op, "gen_ai.agent.name": AGENT_NAME}
    base.update(attrs)
    return sentry_sdk.start_span(name=name, attributes=base)


# --------------------------------------------------------------------------
# The agent loop
# --------------------------------------------------------------------------
def run_agent(mode: str, fixture: dict | None = None) -> dict:
    import sentry_sdk

    if fixture is None:
        fixture = load_fixture()
    model = MockModel()
    conversation_id = f"pipeline-audit-{mode}"
    sentry_sdk.new_trace()  # one trace per audit run, v1/v2 never merge
    sentry_sdk.get_current_scope().set_conversation_id(conversation_id)

    findings: list[dict] = []
    stats = {"tasks_seen": 0, "tool_calls": 0, "broken_tool_calls": 0,
             "model_calls": 0, "input_tokens": 0, "output_tokens": 0,
             "wasted_tokens": 0, "silent_failures_caught": 0,
             "silent_failures_missed": 0}
    summary_cache: dict[str, ModelReply] = {}
    seen_brief_hashes: set[str] = set()

    with span(f"invoke_agent {AGENT_NAME}", "gen_ai.invoke_agent", {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.conversation.id": conversation_id,
        "gen_ai.system_instructions": SYSTEM_INSTRUCTIONS,
        "gen_ai.tool.definitions": TOOL_DEFINITIONS,
        "gen_ai.input.messages": json.dumps([{
            "role": "user",
            "content": f"Audit the bounty pipeline queue in {mode} mode and "
                       "report every silent failure you find.",
        }]),
        "audit.mode": mode,
    }) as root:
        # --- model call 1: plan -------------------------------------------
        prompt = f"Audit the bounty pipeline queue in {mode} mode."
        with span(f"chat {MODEL_NAME}", "gen_ai.chat", {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "local-mock",
            "gen_ai.request.model": MODEL_NAME,
            "gen_ai.input.messages": json.dumps(
                [{"role": "user", "content": prompt}]),
        }) as s:
            reply = model.plan(prompt)
            s.set_attribute("gen_ai.response.model", MODEL_NAME)
            s.set_attribute("gen_ai.usage.input_tokens", reply.input_tokens)
            s.set_attribute("gen_ai.usage.output_tokens", reply.output_tokens)
            s.set_attribute("gen_ai.usage.total_tokens",
                            reply.input_tokens + reply.output_tokens)
            s.set_attribute("gen_ai.response.finish_reasons",
                            json.dumps(["stop"]))
            s.set_attribute("gen_ai.output.messages", json.dumps(
                [{"role": "assistant", "content": reply.text}]))
        stats["model_calls"] += 1
        stats["input_tokens"] += reply.input_tokens
        stats["output_tokens"] += reply.output_tokens

        # --- tool: scan every source --------------------------------------
        tasks: list[dict] = []
        # A missing/non-list "sources" must not crash the audit, and a
        # bare string must not be iterated character by character
        # (nine phantom tool calls for "board_api").
        sources = fixture.get("sources") if isinstance(fixture, dict) else None
        if not isinstance(sources, list):
            sources = []
        # A source listed twice (or padded with spaces) must not
        # double-count tasks/findings or silently scan nothing.
        seen_sources: set[str] = set()
        clean_sources = []
        dropped_sources = 0
        for s in sources:
            if isinstance(s, str) and s.strip():
                if s.strip() not in seen_sources:
                    seen_sources.add(s.strip())
                    clean_sources.append(s.strip())
            else:
                dropped_sources += 1
        # A queue that scans nothing must not read as "0 caught, all
        # quiet": typo'd/non-string/empty sources are exactly the
        # silent zero this agent exists to surface.
        if dropped_sources or not clean_sources:
            caught = mode == "v2"
            findings.append({"kind": "source_empty",
                             "detail": f"{dropped_sources} invalid source "
                                       f"entries, {len(clean_sources)} usable",
                             "caught": caught})
            stats["silent_failures_caught" if caught
                  else "silent_failures_missed"] += 1
        for source in clean_sources:
            attempt = 1
            while True:
                stats["tool_calls"] += 1
                try:
                    with span("execute_tool scan_queue", "gen_ai.execute_tool", {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": "scan_queue",
                        "gen_ai.tool.description":
                            TOOL_DESCRIPTIONS["scan_queue"],
                        "gen_ai.tool.call.id":
                            f"{mode}-tool-{stats['tool_calls']}",
                        "gen_ai.tool.call.arguments": json.dumps(
                            {"source": source, "attempt": attempt}),
                    }) as s:
                        try:
                            found = tool_scan_queue(fixture, source, attempt)
                        except ToolError as exc:
                            # Keep the why on the errored span itself, then
                            # re-raise so the SDK still marks status=error.
                            s.set_attribute("error.type", "ToolError")
                            s.set_attribute("sentry.status.message", str(exc))
                            s.set_attribute("gen_ai.tool.call.result",
                                            json.dumps({"error": str(exc)}))
                            raise
                        s.set_attribute("gen_ai.tool.call.result", json.dumps(
                            {"source": source, "tasks": len(found)}))
                    if not found:
                        # Zero tasks from a named source is ambiguous
                        # (empty queue vs typo'd source); surface it
                        # instead of reporting a quiet green.
                        caught = mode == "v2"
                        findings.append({"kind": "source_empty",
                                         "source": source,
                                         "detail": "scan returned 0 tasks",
                                         "caught": caught})
                        stats["silent_failures_caught" if caught
                              else "silent_failures_missed"] += 1
                    tasks.extend(found)
                    break
                except ToolError as exc:
                    stats["broken_tool_calls"] += 1
                    if mode == "v1":
                        # BUG (intentional, v1): swallow -> "no new work".
                        findings.append({"kind": "source_down_swallowed",
                                         "source": source, "detail": str(exc),
                                         "caught": False})
                        stats["silent_failures_missed"] += 1
                        break
                    # v2: surface it, retry once.
                    findings.append({"kind": "source_down_surfaced",
                                     "source": source, "detail": str(exc),
                                     "caught": True, "attempt": attempt})
                    if attempt >= 2:
                        break
                    attempt += 1
                    stats["silent_failures_caught"] += 1

        # Rows no scan can ever return -- non-dict rows, a malformed
        # source field, or a source nobody listed -- used to vanish
        # with caught=0/missed=0: the audit reported green over work
        # it never saw. (Tasks behind a listed-but-down source are
        # the source_down finding above, not this one.)
        raw_tasks = fixture.get("tasks") if isinstance(fixture, dict) else None
        if isinstance(raw_tasks, list):
            unscanned = sum(
                1 for t in raw_tasks
                if not isinstance(t, dict)
                or not isinstance(t.get("source"), str)
                or t["source"].strip() not in seen_sources)
            if unscanned:
                caught = mode == "v2"
                findings.append({"kind": "unscanned_tasks",
                                 "detail": f"{unscanned} queue rows no "
                                           f"listed source can return",
                                 "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1

        # Same task id arriving from two sources is one task, not two:
        # counting it twice inflates caught/missed and token waste.
        deduped: list[dict] = []
        seen_ids: set[str] = set()
        for task in tasks:
            tid = task.get("id")
            # 7, "7", " 7 " and 7.0 are the same task arriving twice;
            # bool is excluded (True is not task id 1).
            if isinstance(tid, bool) or tid is None:
                id_key = ""
            elif isinstance(tid, float):
                id_key = str(int(tid)) if tid.is_integer() else repr(tid)
            elif isinstance(tid, (str, int)):
                id_key = str(tid).strip()
            else:
                id_key = ""
            if not id_key:
                # A task with no usable id cannot be tracked or
                # deduped; audit it, but surface the hole instead of
                # filing findings under an indistinguishable placeholder.
                caught = mode == "v2"
                findings.append({"kind": "missing_task_id",
                                 "detail": f"unusable id {tid!r}",
                                 "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1
            elif id_key in seen_ids:
                caught = mode == "v2"
                findings.append({"kind": "duplicate_task_id",
                                 "task_id": id_key, "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1
                continue
            else:
                seen_ids.add(id_key)
            deduped.append(task)
        tasks = deduped

        # --- per-task audit -------------------------------------------------
        for task in tasks:
            stats["tasks_seen"] += 1
            task_id = task.get("id", "<missing-id>")
            status = task.get("status", "unknown")

            # evidence gate
            stats["tool_calls"] += 1
            with span("execute_tool check_evidence", "gen_ai.execute_tool", {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "check_evidence",
                "gen_ai.tool.description":
                    TOOL_DESCRIPTIONS["check_evidence"],
                "gen_ai.tool.call.id": f"{mode}-tool-{stats['tool_calls']}",
                "gen_ai.tool.call.arguments": json.dumps(
                    {"task_id": task_id, "status": status}),
            }) as s:
                ev = tool_check_evidence(task)
                s.set_attribute("gen_ai.tool.call.result", json.dumps(ev))
            # " Submitted " / "successfully submitted" / "done ✅" claim
            # done just as much as the canonical spelling.
            claims_done = _claims_done(status)
            evidence_ok = all(ev.values())
            if claims_done and not evidence_ok:
                if mode == "v1":
                    # BUG (intentional, v1): trust the status field.
                    findings.append({"kind": "done_without_evidence",
                                     "task_id": task_id, "evidence": ev,
                                     "caught": False})
                    stats["silent_failures_missed"] += 1
                else:
                    findings.append({"kind": "done_without_evidence",
                                     "task_id": task_id, "evidence": ev,
                                     "caught": True})
                    stats["silent_failures_caught"] += 1

            # deadline parse
            stats["tool_calls"] += 1
            with span("execute_tool parse_deadline", "gen_ai.execute_tool", {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "parse_deadline",
                "gen_ai.tool.description":
                    TOOL_DESCRIPTIONS["parse_deadline"],
                "gen_ai.tool.call.id": f"{mode}-tool-{stats['tool_calls']}",
                "gen_ai.tool.call.arguments": json.dumps(
                    {"task_id": task_id, "deadline": task.get("deadline"),
                     "deadline_tz": task.get("deadline_tz")}),
            }) as s:
                dl = tool_parse_deadline(task, mode)
                s.set_attribute("gen_ai.tool.call.result", json.dumps(dl))
                if dl["flagged"]:
                    s.set_attribute("error.type", "AmbiguousDeadline")
                    s.set_attribute("sentry.status.message",
                                    dl.get("reason", "ambiguous deadline"))
            if dl["tz_guessed"]:
                # v1 only: missing/unknown tz silently became UTC.
                kind = dl.get("kind") or (
                    "tz_assumed_utc" if not task.get("deadline_tz")
                    else "tz_unknown_guessed_utc")
                findings.append({"kind": kind, "task_id": task_id,
                                 "assumed": dl["assumed_tz"],
                                 "detail": dl.get("reason"), "caught": False})
                stats["silent_failures_missed"] += 1
            elif dl["flagged"]:
                if dl.get("kind"):
                    kind = dl["kind"]
                elif "is missing or not" in dl.get("reason", ""):
                    kind = "deadline_unparseable"
                elif not task.get("deadline_tz"):
                    kind = "tz_missing_flagged"
                else:
                    kind = "tz_unknown_flagged"
                caught = mode == "v2"
                findings.append({"kind": kind, "task_id": task_id,
                                 "detail": dl.get("reason"),
                                 "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1

            # summarize (token waste lives here)
            raw_brief = task.get("brief")
            if raw_brief is not None and not isinstance(raw_brief, str):
                # str()-coercing a list/dict/int brief burned a model
                # call summarizing its repr and said nothing.
                caught = mode == "v2"
                findings.append({"kind": "malformed_brief",
                                 "task_id": task_id, "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1
                continue
            brief = raw_brief or ""
            # Whitespace/NFC variants of one brief are one brief;
            # hashing the raw text let "hello world " (or a decomposed
            # accent) dodge the cache and the waste counter. An empty
            # brief must not burn a model call at all -- surface it
            # instead of summarizing nothing.
            normalized_brief = " ".join(
                unicodedata.normalize("NFC", brief).split())
            if not normalized_brief:
                caught = mode == "v2"
                findings.append({"kind": "empty_brief",
                                 "task_id": task_id, "caught": caught})
                stats["silent_failures_caught" if caught
                      else "silent_failures_missed"] += 1
                continue
            digest = hashlib.sha256(
                normalized_brief.encode()).hexdigest()[:12]
            if mode == "v2" and digest in summary_cache:
                continue  # cache hit: no model call, no tokens burned
            with span(f"chat {MODEL_NAME}", "gen_ai.chat", {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": "local-mock",
                "gen_ai.request.model": MODEL_NAME,
                "gen_ai.input.messages": json.dumps(
                    [{"role": "user", "content": "Summarize: " + brief}]),
            }) as s:
                reply = model.summarize(brief)
                s.set_attribute("gen_ai.response.model", MODEL_NAME)
                s.set_attribute("gen_ai.usage.input_tokens", reply.input_tokens)
                s.set_attribute("gen_ai.usage.output_tokens",
                                reply.output_tokens)
                s.set_attribute("gen_ai.usage.total_tokens",
                                reply.input_tokens + reply.output_tokens)
                s.set_attribute("gen_ai.response.finish_reasons",
                                json.dumps(["stop"]))
                s.set_attribute("gen_ai.output.messages", json.dumps(
                    [{"role": "assistant", "content": reply.text}]))
            stats["model_calls"] += 1
            stats["input_tokens"] += reply.input_tokens
            stats["output_tokens"] += reply.output_tokens
            if digest in seen_brief_hashes:
                stats["wasted_tokens"] += reply.input_tokens + reply.output_tokens
            seen_brief_hashes.add(digest)
            summary_cache[digest] = reply

        verdict = ("ALL GREEN (naive: status fields trusted)"
                   if mode == "v1" and stats["silent_failures_caught"] == 0
                   else f"{stats['silent_failures_caught']} silent failures caught")
        root.set_attribute("audit.verdict", verdict)
        root.set_attribute("audit.silent_failures_caught",
                           stats["silent_failures_caught"])
        root.set_attribute("audit.silent_failures_missed",
                           stats["silent_failures_missed"])
        root.set_attribute("audit.tasks_seen", stats["tasks_seen"])
        root.set_attribute("audit.tool_calls", stats["tool_calls"])
        root.set_attribute("audit.broken_tool_calls",
                           stats["broken_tool_calls"])
        root.set_attribute("audit.model_calls", stats["model_calls"])
        root.set_attribute("audit.wasted_tokens", stats["wasted_tokens"])
        root.set_attribute("gen_ai.output.messages", json.dumps([{
            "role": "assistant",
            "content": f"{verdict}; tasks={stats['tasks_seen']} "
                       f"caught={stats['silent_failures_caught']} "
                       f"missed={stats['silent_failures_missed']} "
                       f"wasted_tokens={stats['wasted_tokens']}",
        }]))

    return {"mode": mode, "conversation_id": conversation_id,
            "verdict": verdict, "stats": stats, "findings": findings}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--mode", choices=["v1", "v2", "both"], default="both")
    ap.add_argument("--out", default=str(ROOT / "traces"),
                    help="directory for trace/report JSON")
    args = ap.parse_args(argv)

    try:
        import sentry_sdk  # noqa: F401
    except ImportError:
        print("sentry-sdk not installed. Run: pip install -r agent/requirements.txt",
              file=sys.stderr)
        return 2

    try:
        dsn_present, capture = init_tracing()
    except ValueError:
        print("ERROR: SENTRY_DSN is set but malformed (value not "
              "printed). Delivery NOT proven; re-copy it from "
              "Project Settings -> Client Keys (DSN).",
              file=sys.stderr)
        return 3
    modes = ["v1", "v2"] if args.mode == "both" else [args.mode]
    reports = [run_agent(m) for m in modes]

    import sentry_sdk
    flush_pending = {"count": 0}

    def _on_flush_pending(pending, _timeout):
        flush_pending["count"] = pending

    try:
        flush_timeout = float(os.environ.get("SENTRY_FLUSH_TIMEOUT", "10"))
    except ValueError:
        flush_timeout = 10.0
    if not math.isfinite(flush_timeout) or not 0 < flush_timeout <= 60:
        flush_timeout = 10.0
    sentry_sdk.flush(timeout=flush_timeout, callback=_on_flush_pending)
    # flush() returning proves nothing; only transport evidence does.
    delivery = None
    sent_to_sentry = False
    if dsn_present:
        transport = sentry_sdk.get_client().transport
        if hasattr(transport, "evidence"):
            # The flush callback fires at the 0.1s mark, not at the end,
            # so its count would false-negative a slow-but-delivered run.
            # Final pending = span envelopes neither delivered nor failed.
            probe = transport.evidence(0)
            unresolved = max(0, probe["submitted_span_envelopes"]
                             - probe["delivered_span_envelopes"]
                             - probe["failed_span_envelopes"])
            delivery = transport.evidence(unresolved)
            delivery["flush_pending_at_first_check"] = flush_pending["count"]
            sent_to_sentry = delivery_verdict(
                delivery["submitted_span_envelopes"],
                delivery["delivered_span_envelopes"],
                delivery["failed_span_envelopes"],
                delivery["flush_pending"])
        else:
            delivery = {"error": "transport has no delivery evidence"}

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    spans = capture.span_items() if capture else []
    report = {
        "agent": AGENT_NAME,
        "model": MODEL_NAME,
        "model_note": "deterministic local planner; token counts are "
                      "length-based estimates, not a hosted LLM bill",
        "sent_to_sentry": sent_to_sentry,
        "delivery_evidence": delivery,
        "transport_note": ("real Sentry DSN; every span envelope got "
                           "HTTP 2xx and flush left nothing pending"
                           if sent_to_sentry else
                           "SENTRY_DSN set but delivery NOT proven "
                           "(see delivery_evidence); do not claim sent"
                           if dsn_present else
                           "NO SENTRY_DSN: local capture transport only, "
                           "envelopes never left this machine"),
        "runs": reports,
        "captured_span_count": len(spans),
    }
    (out / "audit-report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    # Always (over)write: on a real-DSN run this is an empty list, so stale
    # local-capture spans can never sit next to a sent_to_sentry=true report
    # and be mistaken for evidence from that run.
    (out / "captured-spans.json").write_text(
        json.dumps(spans, indent=2, ensure_ascii=False), encoding="utf-8")

    for r in reports:
        s = r["stats"]
        print(f"[{r['mode']}] verdict: {r['verdict']}")
        print(f"[{r['mode']}] tasks={s['tasks_seen']} tool_calls={s['tool_calls']} "
              f"broken={s['broken_tool_calls']} model_calls={s['model_calls']} "
              f"tokens_in={s['input_tokens']} tokens_out={s['output_tokens']} "
              f"wasted={s['wasted_tokens']} "
              f"caught={s['silent_failures_caught']} missed={s['silent_failures_missed']}")
    print(f"sent_to_sentry={sent_to_sentry} captured_spans={len(spans)} "
          f"-> {out}/audit-report.json")
    if not dsn_present:
        print("NOTE: no SENTRY_DSN set; this was a LOCAL MOCK capture. "
              "Set SENTRY_DSN and re-run for real Sentry Agent Tracing.")
        return 0
    if not sent_to_sentry:
        print("ERROR: SENTRY_DSN was set but delivery is NOT proven "
              f"(evidence={delivery}). sent_to_sentry stays False.",
              file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
