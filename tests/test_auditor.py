"""Stdlib unittest suite. Run: python3 -m unittest discover -s tests -v
(needs sentry-sdk installed; see agent/requirements.txt)"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import pipeline_auditor as pa  # noqa: E402


class TestTools(unittest.TestCase):
    def setUp(self):
        self.fixture = pa.load_fixture()

    def test_board_api_down_then_up(self):
        with self.assertRaises(pa.ToolError):
            pa.tool_scan_queue(self.fixture, "board_api", attempt=1)
        self.assertEqual(len(pa.tool_scan_queue(self.fixture, "board_api", 2)), 3)

    def test_tz_missing_v1_guesses_v2_flags(self):
        task = {"deadline": "2026-12-27 23:59", "deadline_tz": None}
        v1 = pa.tool_parse_deadline(task, "v1")
        v2 = pa.tool_parse_deadline(task, "v2")
        self.assertEqual(v1["assumed_tz"], "UTC")
        self.assertFalse(v1["flagged"])
        self.assertTrue(v2["flagged"])
        self.assertIsNone(v2["utc"])

    def test_tz_pst_converts(self):
        task = {"deadline": "2026-12-27 23:59", "deadline_tz": "PST"}
        out = pa.tool_parse_deadline(task, "v2")
        self.assertEqual(out["utc"], "2026-12-28T07:59:00+00:00")


class TestRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sent, cls.capture = pa.init_tracing()
        cls.v1 = pa.run_agent("v1")
        cls.v2 = pa.run_agent("v2")
        import sentry_sdk
        sentry_sdk.flush(timeout=5)
        cls.spans = cls.capture.span_items() if cls.capture else []

    def test_no_dsn_means_local_capture(self):
        # In CI/dev without SENTRY_DSN we must never claim real delivery.
        if not __import__("os").environ.get("SENTRY_DSN"):
            self.assertFalse(self.sent)
            self.assertGreater(len(self.spans), 0)

    def test_v1_misses_everything_and_says_green(self):
        s = self.v1["stats"]
        self.assertEqual(s["silent_failures_caught"], 0)
        # missed among the 6 tasks v1 could see: 1 swallowed source +
        # T-02 done-without-evidence + T-03 tz guess = 3. Three more
        # (T-04/T-05 evidence, T-05 tz) were hidden inside the swallowed
        # board_api scan and never even reached the audit loop.
        self.assertEqual(s["silent_failures_missed"], 3)
        self.assertEqual(s["tasks_seen"], 6)
        self.assertIn("ALL GREEN", self.v1["verdict"])

    def test_v2_catches_all_classes(self):
        s = self.v2["stats"]
        kinds = {f["kind"] for f in self.v2["findings"] if f["caught"]}
        self.assertIn("source_down_surfaced", kinds)
        self.assertIn("done_without_evidence", kinds)
        self.assertIn("tz_missing_flagged", kinds)
        self.assertEqual(s["silent_failures_missed"], 0)
        self.assertGreaterEqual(s["silent_failures_caught"], 5)

    def test_v2_sees_more_tasks_and_wastes_no_tokens(self):
        self.assertGreater(self.v2["stats"]["tasks_seen"],
                           self.v1["stats"]["tasks_seen"])  # retry recovers board_api
        self.assertGreater(self.v1["stats"]["wasted_tokens"], 0)
        self.assertEqual(self.v2["stats"]["wasted_tokens"], 0)
        self.assertLess(self.v2["stats"]["model_calls"],
                        self.v1["stats"]["model_calls"] + 3)  # cache offsets extra tasks

    def test_span_shape_is_gen_ai(self):
        if not self.spans:
            self.skipTest("real DSN run: spans went to Sentry, not local capture")
        ops = {sp["attributes"]["sentry.op"]["value"] for sp in self.spans}
        self.assertEqual(ops, {"gen_ai.invoke_agent", "gen_ai.chat",
                               "gen_ai.execute_tool"})
        chats = [sp for sp in self.spans
                 if sp["attributes"]["sentry.op"]["value"] == "gen_ai.chat"]
        for c in chats:
            self.assertIn("gen_ai.usage.input_tokens", c["attributes"])
            self.assertEqual(
                c["attributes"]["gen_ai.request.model"]["value"], pa.MODEL_NAME)
        roots = [sp for sp in self.spans
                 if sp["attributes"]["sentry.op"]["value"] == "gen_ai.invoke_agent"]
        self.assertEqual(len(roots), 2)  # one per mode
        # every non-root span hangs under a root trace
        root_traces = {r["trace_id"] for r in roots}
        for sp in self.spans:
            self.assertIn(sp["trace_id"], root_traces)


class TestMalformedInput(unittest.TestCase):
    """One bad task must never kill the audit (found 2026-12-24: unknown
    timezone / malformed deadline / non-dict evidence all crashed v1+v2)."""

    def test_unknown_tz_v1_guesses_v2_flags(self):
        task = {"deadline": "2026-12-28 15:59", "deadline_tz": "Mars/Olympus"}
        v1 = pa.tool_parse_deadline(task, "v1")
        v2 = pa.tool_parse_deadline(task, "v2")
        self.assertTrue(v1["tz_guessed"])
        self.assertEqual(v1["assumed_tz"], "UTC")
        self.assertTrue(v2["flagged"])
        self.assertIsNone(v2["utc"])

    def test_iana_and_case_insensitive_tz(self):
        sh = pa.tool_parse_deadline(
            {"deadline": "2026-12-28 15:59", "deadline_tz": "Asia/Shanghai"}, "v2")
        self.assertEqual(sh["utc"], "2026-12-28T07:59:00+00:00")
        ny = pa.tool_parse_deadline(
            {"deadline": "2026-12-27 23:59", "deadline_tz": "America/New_York"}, "v2")
        self.assertEqual(ny["utc"], "2026-12-28T04:59:00+00:00")  # EST in Dec
        low = pa.tool_parse_deadline(
            {"deadline": "2026-12-28 15:59", "deadline_tz": " cst "}, "v2")
        self.assertEqual(low["utc"], sh["utc"])

    def test_malformed_deadline_flagged_not_crash(self):
        for task in ({"deadline": "28/12/2026", "deadline_tz": "UTC"},
                     {"deadline_tz": "UTC"}, {"deadline": None}):
            for mode in ("v1", "v2"):
                out = pa.tool_parse_deadline(task, mode)
                self.assertTrue(out["flagged"], (task, mode))
                self.assertIsNone(out["utc"])

    def test_non_dict_evidence_is_no_evidence(self):
        for ev in ("yes", None, [True, True, True]):
            out = pa.tool_check_evidence({"evidence": ev})
            self.assertEqual(out, {"gate_check_pass": False,
                                   "recheck_file": False,
                                   "platform_readback": False})

    def test_scan_unknown_source_and_missing_fields(self):
        self.assertEqual(pa.tool_scan_queue(self._fx(), "nope", 1), [])
        self.assertEqual(len(pa.tool_scan_queue(self._fx(), "dev_challenges", 1)), 1)

    @staticmethod
    def _fx():
        return {"tasks": [{"id": "X", "source": "dev_challenges"}, {"id": "Y"}]}

    def test_truthy_evidence_standins_are_not_evidence(self):
        # bool("false") is True: string/number stand-ins waved through
        # the evidence gate before 2026-12-24. Only literal True counts.
        for bad in ("false", "no", "0", 0.5, 1, [True]):
            out = pa.tool_check_evidence({"evidence": {
                "gate_check_pass": bad, "recheck_file": bad,
                "platform_readback": bad}})
            self.assertEqual(out, {"gate_check_pass": False,
                                   "recheck_file": False,
                                   "platform_readback": False}, bad)
        ok = pa.tool_check_evidence({"evidence": {
            "gate_check_pass": True, "recheck_file": True,
            "platform_readback": True}})
        self.assertTrue(all(ok.values()))

    def test_scan_survives_non_dict_rows(self):
        fx = {"tasks": ["junk", None, {"id": "A", "source": "s"}]}
        self.assertEqual([t["id"] for t in pa.tool_scan_queue(fx, "s", 1)],
                         ["A"])
        self.assertEqual(pa.tool_scan_queue({"tasks": {"source": "s"}},
                                            "s", 1), [])
        self.assertEqual(pa.tool_scan_queue("junk", "s", 1), [])

    def test_status_case_and_space_still_claims_done(self):
        pa.init_tracing()
        fx = {"sources": ["s"], "tasks": [
            {"id": "C1", "source": "s", "status": " Submitted ",
             "evidence": {}, "deadline": "2026-12-28 15:59",
             "deadline_tz": "UTC", "brief": "b"}]}
        out = pa.run_agent("v2", fixture=fx)
        self.assertIn("done_without_evidence",
                      {f["kind"] for f in out["findings"] if f["caught"]})

    def test_missing_or_string_sources_do_not_crash_or_fan_out(self):
        pa.init_tracing()
        out = pa.run_agent("v2", fixture={"tasks": []})
        self.assertEqual(out["stats"]["tasks_seen"], 0)
        out = pa.run_agent("v2", fixture={"sources": "board_api",
                                          "tasks": []})
        self.assertEqual(out["stats"]["tool_calls"], 0)


class TestGateDodges20261225(unittest.TestCase):
    """Round 2026-12-25: synonyms/duplicates/padding dodged the gate."""

    def _fx(self, status="submitted", sources=("s",), tasks=None):
        task = {"id": "X1", "source": "s", "status": status,
                "evidence": {}, "deadline": "2026-12-28 15:59",
                "deadline_tz": "UTC", "brief": "b"}
        return {"sources": list(sources),
                "tasks": tasks if tasks is not None else [task]}

    def test_status_synonyms_and_punctuation_claim_done(self):
        for status in ("completed", "Finished", "success", "passed",
                       "submitted.", "done!"):
            out = pa.run_agent("v2", fixture=self._fx(status=status))
            self.assertIn("done_without_evidence",
                          {f["kind"] for f in out["findings"] if f["caught"]},
                          status)

    def test_duplicate_and_padded_sources_do_not_double_count(self):
        out = pa.run_agent("v2", fixture=self._fx(sources=("s", " s ", "s")))
        self.assertEqual(out["stats"]["tasks_seen"], 1)
        self.assertEqual(out["stats"]["silent_failures_caught"], 1)
        out = pa.run_agent("v2", fixture=self._fx(sources=(" s ",)))
        self.assertEqual(out["stats"]["tasks_seen"], 1)  # not silent zero

    def test_duplicate_task_id_across_sources_counted_once(self):
        task = self._fx()["tasks"][0]
        out = pa.run_agent("v2", fixture=self._fx(
            sources=("s", "s2"),
            tasks=[task, dict(task, source="s2")]))
        self.assertEqual(out["stats"]["tasks_seen"], 1)
        self.assertIn("duplicate_task_id",
                      {f["kind"] for f in out["findings"] if f["caught"]})

    def test_explicit_offset_and_lowercase_iana_tz(self):
        for tz in ("+08:00", "+0800", "UTC+8", "asia/shanghai"):
            out = pa.tool_parse_deadline(
                {"deadline": "2026-12-28 15:59", "deadline_tz": tz}, "v2")
            self.assertEqual(out["utc"], "2026-12-28T07:59:00+00:00", tz)
            self.assertFalse(out["flagged"], tz)
        z = pa.tool_parse_deadline(
            {"deadline": "2026-12-28 15:59", "deadline_tz": "Z"}, "v2")
        self.assertEqual(z["utc"], "2026-12-28T15:59:00+00:00")

    def test_iso_deadline_formats_parse(self):
        for raw in ("2026-12-28T15:59", "2026-12-28 15:59:00",
                    "2026-12-28T15:59:30"):
            out = pa.tool_parse_deadline(
                {"deadline": raw, "deadline_tz": "UTC"}, "v2")
            self.assertFalse(out["flagged"], raw)
            self.assertTrue(out["utc"].startswith("2026-12-28T15:59"), raw)


class TestBlindReview20261225(unittest.TestCase):
    """Blind-review round: single-digit-hour offsets and embedded ISO
    offsets were false-flagged; out-of-range offsets were accepted."""

    def test_single_digit_hour_offset_parses(self):
        for tz, utc in (("+8:30", "2026-12-28T07:29:00+00:00"),
                        ("UTC+8:30", "2026-12-28T07:29:00+00:00"),
                        ("+8:00", "2026-12-28T07:59:00+00:00"),
                        ("+5:30", "2026-12-28T10:29:00+00:00")):
            out = pa.tool_parse_deadline(
                {"deadline": "2026-12-28 15:59", "deadline_tz": tz}, "v2")
            self.assertEqual(out["utc"], utc, tz)
            self.assertFalse(out["flagged"], tz)
        for tz in ("+14:30", "-12:30", "+8:60"):
            out = pa.tool_parse_deadline(
                {"deadline": "2026-12-28 15:59", "deadline_tz": tz}, "v2")
            self.assertTrue(out["flagged"], tz)
            self.assertIsNone(out["utc"], tz)

    def test_embedded_iso_offset_is_unambiguous(self):
        for raw, utc in (("2026-12-28T15:59+08:00",
                          "2026-12-28T07:59:00+00:00"),
                         ("2026-12-28T15:59Z",
                          "2026-12-28T15:59:00+00:00")):
            for mode in ("v1", "v2"):
                out = pa.tool_parse_deadline(
                    {"deadline": raw, "deadline_tz": None}, mode)
                self.assertEqual(out["utc"], utc, (raw, mode))
                self.assertFalse(out["flagged"], (raw, mode))
                self.assertFalse(out["tz_guessed"], (raw, mode))
        # Date-only stays flagged: midnight is a guess, not a deadline.
        out = pa.tool_parse_deadline(
            {"deadline": "2026-12-28", "deadline_tz": "UTC"}, "v2")
        self.assertTrue(out["flagged"])


class TestExactNumbersAndSpans(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sent, cls.capture = pa.init_tracing()
        cls.v1 = pa.run_agent("v1")
        cls.v2 = pa.run_agent("v2")
        import sentry_sdk
        sentry_sdk.flush(timeout=5)
        cls.spans = cls.capture.span_items() if cls.capture else []

    def test_exact_stats_match_post(self):
        self.assertEqual(self.v1["stats"], {
            "tasks_seen": 6, "tool_calls": 15, "broken_tool_calls": 1,
            "model_calls": 7, "input_tokens": 146, "output_tokens": 147,
            "wasted_tokens": 45, "silent_failures_caught": 0,
            "silent_failures_missed": 3})
        self.assertEqual(self.v2["stats"], {
            "tasks_seen": 9, "tool_calls": 22, "broken_tool_calls": 1,
            "model_calls": 8, "input_tokens": 166, "output_tokens": 169,
            "wasted_tokens": 0, "silent_failures_caught": 6,
            "silent_failures_missed": 0})
        caught_ids = [(f["kind"], f.get("task_id"))
                      for f in self.v2["findings"] if f["caught"]]
        self.assertEqual(caught_ids, [
            ("source_down_surfaced", None),
            ("done_without_evidence", "T-02"),
            ("tz_missing_flagged", "T-03"),
            ("done_without_evidence", "T-04"),
            ("done_without_evidence", "T-05"),
            ("tz_missing_flagged", "T-05")])

    def test_span_enrichment(self):
        if not self.spans:
            self.skipTest("real DSN run")
        self.assertEqual(len(self.spans), 54)
        for sp in self.spans:  # conversation id on every span, not just root
            self.assertIn(sp["attributes"]["gen_ai.conversation.id"]["value"],
                          ("pipeline-audit-v1", "pipeline-audit-v2"))
        roots = [sp for sp in self.spans
                 if sp["attributes"]["sentry.op"]["value"] == "gen_ai.invoke_agent"]
        for r in roots:
            for key in ("gen_ai.system_instructions", "gen_ai.tool.definitions",
                        "gen_ai.input.messages", "gen_ai.output.messages",
                        "audit.verdict", "audit.tasks_seen",
                        "audit.wasted_tokens"):
                self.assertIn(key, r["attributes"])
            json.loads(r["attributes"]["gen_ai.tool.definitions"]["value"])
        chats = [sp for sp in self.spans
                 if sp["attributes"]["sentry.op"]["value"] == "gen_ai.chat"]
        for c in chats:
            a = c["attributes"]
            self.assertEqual(a["gen_ai.response.model"]["value"], pa.MODEL_NAME)
            self.assertEqual(a["gen_ai.usage.total_tokens"]["value"],
                             a["gen_ai.usage.input_tokens"]["value"]
                             + a["gen_ai.usage.output_tokens"]["value"])
            self.assertEqual(json.loads(
                a["gen_ai.response.finish_reasons"]["value"]), ["stop"])
        tools = [sp for sp in self.spans
                 if sp["attributes"]["sentry.op"]["value"] == "gen_ai.execute_tool"]
        call_ids = [t["attributes"]["gen_ai.tool.call.id"]["value"] for t in tools]
        self.assertEqual(len(call_ids), len(set(call_ids)))  # unique per call
        for t in tools:
            self.assertIn("gen_ai.tool.description", t["attributes"])
            json.loads(t["attributes"]["gen_ai.tool.call.arguments"]["value"])
        errors = [sp for sp in self.spans if sp.get("status") == "error"]
        self.assertEqual(len(errors), 2)  # one swallowed/surfaced 503 per run
        for e in errors:  # errored span carries the why, not just the status
            self.assertEqual(e["attributes"]["error.type"]["value"], "ToolError")
            self.assertIn("503", e["attributes"]["sentry.status.message"]["value"])
            self.assertIn("error", json.loads(
                e["attributes"]["gen_ai.tool.call.result"]["value"]))

    def test_malformed_queue_completes(self):
        fixture = {"sources": ["dev_challenges"], "tasks": [
            {"id": "B-1", "source": "dev_challenges", "status": "submitted",
             "evidence": "yes", "deadline": "soon", "deadline_tz": "Nowhere/X"},
            {"source": "dev_challenges"},  # everything else missing
        ]}
        pa.init_tracing()
        out = pa.run_agent("v2", fixture=fixture)
        self.assertEqual(out["stats"]["tasks_seen"], 2)
        kinds = {f["kind"] for f in out["findings"] if f["caught"]}
        self.assertIn("done_without_evidence", kinds)
        self.assertIn("deadline_unparseable", kinds)
        self.assertEqual(out["stats"]["silent_failures_missed"], 0)


class TestMain(unittest.TestCase):
    def test_main_writes_honest_local_report(self):
        if os.environ.get("SENTRY_DSN"):
            self.skipTest("real DSN in env")
        with tempfile.TemporaryDirectory() as td:
            rc = pa.main(["--mode", "both", "--out", td])
            self.assertEqual(rc, 0)
            report = json.loads((Path(td) / "audit-report.json").read_text())
            spans = json.loads((Path(td) / "captured-spans.json").read_text())
            self.assertFalse(report["sent_to_sentry"])
            self.assertEqual(report["captured_span_count"], 54)
            self.assertEqual(len(spans), 54)


class TestDeliveryVerdict(unittest.TestCase):
    def test_only_full_2xx_evidence_is_true(self):
        self.assertTrue(pa.delivery_verdict(2, 2, 0, 0))
        self.assertFalse(pa.delivery_verdict(0, 0, 0, 0))   # nothing sent
        self.assertFalse(pa.delivery_verdict(2, 1, 1, 0))   # one failed
        self.assertFalse(pa.delivery_verdict(2, 0, 2, 0))   # unreachable DSN
        self.assertFalse(pa.delivery_verdict(2, 2, 0, 1))   # flush pending
        self.assertFalse(pa.delivery_verdict(2, 3, 0, 0))   # inconsistent

    def test_placeholder_dsn_is_not_sent(self):
        # Regression: a set-but-unreachable DSN used to report
        # sent_to_sentry=True. It must stay False with nonzero exit.
        old = {k: os.environ.get(k) for k in
               ("SENTRY_DSN", "SENTRY_FLUSH_TIMEOUT")}
        os.environ["SENTRY_DSN"] = "https://public@example.invalid/1"
        os.environ["SENTRY_FLUSH_TIMEOUT"] = "3"
        try:
            with tempfile.TemporaryDirectory() as td:
                rc = pa.main(["--mode", "v2", "--out", td])
                self.assertEqual(rc, 3)
                report = json.loads(
                    (Path(td) / "audit-report.json").read_text())
                self.assertFalse(report["sent_to_sentry"])
                ev = report["delivery_evidence"]
                self.assertGreater(ev["submitted_span_envelopes"], 0)
                self.assertEqual(ev["delivered_span_envelopes"], 0)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            pa.init_tracing()  # restore local-capture client for other tests




class TestIdle0520Probes(unittest.TestCase):
    """2026-12-25 05:20 round: blind-review P1 residuals, probed live."""

    def _fx(self, tasks, sources=("s",)):
        return {"sources": list(sources), "tasks": tasks}

    def _task(self, **kw):
        t = {"id": "X1", "source": "s", "status": "submitted",
             "evidence": {}, "deadline": "2026-12-28 15:59",
             "deadline_tz": "UTC", "brief": "b"}
        t.update(kw)
        return t

    def test_status_phrases_claim_done_negations_do_not(self):
        pa.init_tracing()
        for st in ("successfully submitted", "done ✅", "已提交",
                   "complete:", "submitted ✅", "submitted?", "done (pending review)",
                   "已提交，待审核"):
            out = pa.run_agent("v2", fixture=self._fx([self._task(status=st)]))
            self.assertIn("done_without_evidence",
                          {f["kind"] for f in out["findings"] if f["caught"]},
                          st)
        for st in ("not submitted", "未提交", "in_progress", "待提交"):
            out = pa.run_agent("v2", fixture=self._fx([self._task(status=st)]))
            self.assertNotIn("done_without_evidence",
                             {f["kind"] for f in out["findings"]}, st)

    def test_silent_zero_sources_are_surfaced(self):
        pa.init_tracing()
        for sources in ([], ["typo_source"], [123, None]):
            out = pa.run_agent("v2", fixture=self._fx(
                [self._task(status="in_progress")], sources=sources))
            self.assertEqual(out["stats"]["tasks_seen"], 0, sources)
            self.assertIn("source_empty",
                          {f["kind"] for f in out["findings"] if f["caught"]},
                          sources)

    def test_int_and_padded_ids_dedupe(self):
        pa.init_tracing()
        for ids in ((7, 7), (" X1 ", "X1"), (7, "7")):
            tasks = [self._task(id=ids[0]),
                     self._task(id=ids[1], source="s2")]
            out = pa.run_agent("v2", fixture=self._fx(
                tasks, sources=("s", "s2")))
            self.assertEqual(out["stats"]["tasks_seen"], 1, ids)
            self.assertIn("duplicate_task_id",
                          {f["kind"] for f in out["findings"] if f["caught"]},
                          ids)

    def test_brief_whitespace_variants_hit_cache_empty_skips_model(self):
        pa.init_tracing()
        tasks = [self._task(id="B1", brief="hello world",
                            status="in_progress"),
                 self._task(id="B2", brief="hello  world ",
                            status="in_progress")]
        out = pa.run_agent("v2", fixture=self._fx(tasks))
        self.assertEqual(out["stats"]["model_calls"], 2)  # plan + 1 summary
        self.assertEqual(out["stats"]["wasted_tokens"], 0)
        tasks = [self._task(id="B1", brief="", status="in_progress"),
                 self._task(id="B2", brief="   ", status="in_progress")]
        out = pa.run_agent("v2", fixture=self._fx(tasks))
        self.assertEqual(out["stats"]["model_calls"], 1)  # plan only
        self.assertEqual(
            [f["kind"] for f in out["findings"] if f["caught"]],
            ["empty_brief", "empty_brief"])

class TestIdle0720Probes(unittest.TestCase):
    """2026-12-25 07:20 round: negation scope, DST, coercion holes."""

    def _fx(self, tasks, sources=("s",)):
        return {"sources": list(sources), "tasks": tasks}

    def _task(self, **kw):
        t = {"id": "X1", "source": "s", "status": "submitted",
             "evidence": {}, "deadline": "2026-12-28 15:59",
             "deadline_tz": "UTC", "brief": "b"}
        t.update(kw)
        return t

    def test_negation_only_negates_its_clause(self):
        pa.init_tracing()
        for st in ("submitted, not yet approved", "done, not yet reviewed",
                   "已提交，未审核", "完成，未验收", "done/pending",
                   "status:done", "shipped", "提交完毕"):
            out = pa.run_agent("v2", fixture=self._fx([self._task(status=st)]))
            self.assertIn("done_without_evidence",
                          {f["kind"] for f in out["findings"] if f["caught"]},
                          st)
        for st in ("not submitted", "未提交", "not done yet", "尚未完成",
                   "waiting: not submitted", "完成度 50%"):
            self.assertFalse(pa._claims_done(st), st)

    def test_deadline_offset_range_gmt_padding_and_dst(self):
        for raw in ("2026-12-28T15:59+15:00", "2026-12-28T15:59-13:00"):
            out = pa.tool_parse_deadline(
                {"deadline": raw, "deadline_tz": None}, "v2")
            self.assertTrue(out["flagged"], raw)
            self.assertEqual(out["kind"], "deadline_offset_out_of_range")
        for raw, tz, utc in (
                (" 2026-12-28 15:59 ", "UTC", "2026-12-28T15:59:00+00:00"),
                ("2026-12-28 15:59", "GMT+2", "2026-12-28T13:59:00+00:00"),
                ("2026-12-28 15:59", "GMT-5", "2026-12-28T20:59:00+00:00"),
                ("2026-12-28 15:59:30.500", "UTC",
                 "2026-12-28T15:59:30.500000+00:00")):
            out = pa.tool_parse_deadline(
                {"deadline": raw, "deadline_tz": tz}, "v2")
            self.assertEqual(out["utc"], utc, (raw, tz))
            self.assertFalse(out["flagged"], (raw, tz))
        # DST gap (does not exist) and overlap (happens twice): v2
        # flags, v1's fold=0 guess is labelled, never silent.
        for raw, kind in (("2026-03-08 02:30", "tz_dst_gap_flagged"),
                          ("2026-11-01 01:30", "tz_dst_ambiguous_flagged")):
            task = {"deadline": raw, "deadline_tz": "America/New_York"}
            v2 = pa.tool_parse_deadline(task, "v2")
            self.assertTrue(v2["flagged"], raw)
            self.assertEqual(v2["kind"], kind)
            v1 = pa.tool_parse_deadline(task, "v1")
            self.assertTrue(v1["tz_guessed"], raw)
            self.assertEqual(v1["kind"], "tz_dst_guessed")

    def test_malformed_brief_and_nfc_cache(self):
        pa.init_tracing()
        for bad in (["a"], {"a": 1}, 123, True):
            out = pa.run_agent("v2", fixture=self._fx(
                [self._task(brief=bad, status="in_progress")]))
            self.assertEqual(out["stats"]["model_calls"], 1, bad)  # plan
            self.assertEqual([f["kind"] for f in out["findings"]
                              if f["caught"]], ["malformed_brief"], bad)
        composed = "caf\u00e9 brief text here"
        decomposed = "cafe\u0301 brief text here"
        out = pa.run_agent("v2", fixture=self._fx([
            self._task(id="B1", brief=composed, status="in_progress"),
            self._task(id="B2", brief=decomposed, status="in_progress")]))
        self.assertEqual(out["stats"]["model_calls"], 2)  # plan + 1 summary
        self.assertEqual(out["stats"]["wasted_tokens"], 0)

    def test_float_and_missing_ids(self):
        pa.init_tracing()
        out = pa.run_agent("v2", fixture=self._fx(
            [self._task(id=7.0), self._task(id=7, source="s2")],
            sources=("s", "s2")))
        self.assertEqual(out["stats"]["tasks_seen"], 1)
        self.assertIn("duplicate_task_id",
                      {f["kind"] for f in out["findings"] if f["caught"]})
        no_id = self._task(status="in_progress")
        del no_id["id"]
        out = pa.run_agent("v2", fixture=self._fx(
            [no_id, self._task(id="  ", status="in_progress"),
             self._task(id=True, status="in_progress")]))
        self.assertEqual(out["stats"]["tasks_seen"], 3)  # still audited
        self.assertEqual(
            [f["kind"] for f in out["findings"] if f["caught"]],
            ["missing_task_id"] * 3)


class TestIdle1320Probes(unittest.TestCase):
    """2026-12-25 13:20 round: DSN-injection failure paths, probed live.
    A mangled DSN crashed with a traceback (exit 1, no report) and
    SENTRY_FLUSH_TIMEOUT=inf crashed flush; both must be clean
    "delivery not proven" outcomes, never a claim of sent."""

    def _with_env(self, env, fn):
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            return fn()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            pa.init_tracing()  # restore local-capture client

    def test_malformed_dsn_is_clean_exit_3(self):
        for bad in ("not-a-dsn", "ftp://public@example.invalid/1",
                    "https://public@example.invalid/abc"):
            def run():
                with tempfile.TemporaryDirectory() as td:
                    return pa.main(["--mode", "v2", "--out", td])
            self.assertEqual(self._with_env({"SENTRY_DSN": bad}, run), 3, bad)

    def test_bad_flush_timeout_falls_back_not_crashes(self):
        for t in ("inf", "nan", "-5", "0", "9999", "abc"):
            def run():
                with tempfile.TemporaryDirectory() as td:
                    rc = pa.main(["--mode", "v2", "--out", td])
                    report = json.loads(
                        (Path(td) / "audit-report.json").read_text())
                    return rc, report["sent_to_sentry"]
            rc, sent = self._with_env(
                {"SENTRY_DSN": "https://public@example.invalid/1",
                 "SENTRY_FLUSH_TIMEOUT": t}, run)
            self.assertEqual((rc, sent), (3, False), t)

    def test_percent_and_resubmitted_claim_done(self):
        for s in ("resubmitted", "完成度100%", "已100%完成",
                  "100%完成", "not done, resubmitted"):
            self.assertTrue(pa._claims_done(s), s)
        for s in ("完成度50%", "unsubmitted", "未完成100%"):
            self.assertFalse(pa._claims_done(s), s)


class TestIdle2320Probes(unittest.TestCase):
    """2026-12-25 23:20 round: boundary overflow, unscanned rows,
    queue-overflow delivery counting, environment pinning."""

    def test_deadline_utc_overflow_flags_not_crashes(self):
        for task in ({"deadline": "9999-12-31 23:59", "deadline_tz": "PST"},
                     {"deadline": "0001-01-01 00:30",
                      "deadline_tz": "+14:00"},
                     {"deadline": "9999-12-31T23:59-08:00",
                      "deadline_tz": None},
                     {"deadline": "0001-01-01T00:30+14:00",
                      "deadline_tz": None},
                     {"deadline": "9999-12-31 23:59",
                      "deadline_tz": "America/New_York"}):
            for mode in ("v1", "v2"):
                out = pa.tool_parse_deadline(task, mode)
                self.assertTrue(out["flagged"], (task, mode))
                self.assertEqual(out["kind"], "deadline_out_of_range",
                                 (task, mode))
                self.assertIsNone(out["utc"], (task, mode))

    def test_unscanned_rows_are_surfaced_not_vanished(self):
        pa.init_tracing()
        base = {"status": "submitted", "evidence": {},
                "deadline": "2027-01-01 10:00", "deadline_tz": "CST",
                "brief": "some brief text"}
        fixture = {"sources": ["dev_challenges"], "tasks": [
            dict(base, id="A", source="dev_challenges",
                 status="in_progress"),
            dict(base, id="B", source=123),
            dict(base, id="C", source="typo_source"),
            "not-a-dict", 42]}
        out = pa.run_agent("v2", fixture=fixture)
        self.assertEqual(out["stats"]["tasks_seen"], 1)
        caught = [f for f in out["findings"] if f["caught"]]
        self.assertEqual([f["kind"] for f in caught], ["unscanned_tasks"])
        self.assertIn("4 queue rows", caught[0]["detail"])
        out_v1 = pa.run_agent("v1", fixture=fixture)
        self.assertIn("unscanned_tasks",
                      {f["kind"] for f in out_v1["findings"]
                       if not f["caught"]})

    def test_queue_overflow_envelope_still_counts_as_submitted(self):
        # An envelope dropped on a full SDK queue never reaches
        # _send_envelope; it must still count against delivery.
        import threading
        cls = pa._tracking_transport_class()
        transport = cls.__new__(cls)
        transport._lock = threading.Lock()
        transport.submitted = transport.delivered = transport.failed = 0
        transport.http_statuses = []
        transport._last_status = None

        class Item:
            type = "span"

        class Envelope:
            items = [Item()]

        class FullQueueWorker:
            def submit(self, fn):
                return False  # queue full: envelope dropped

        transport._worker = FullQueueWorker()
        transport.on_dropped_event = lambda reason: None
        transport.record_lost_event = lambda reason, item=None: None
        transport.capture_envelope(Envelope())
        ev = transport.evidence(flush_pending=1)
        self.assertEqual(ev["submitted_span_envelopes"], 1)
        self.assertEqual(ev["delivered_span_envelopes"], 0)
        self.assertFalse(pa.delivery_verdict(
            ev["submitted_span_envelopes"], ev["delivered_span_envelopes"],
            ev["failed_span_envelopes"], ev["flush_pending"]))

    def test_environment_pinned_challenge_not_inherited(self):
        import sentry_sdk
        old = {k: os.environ.get(k) for k in ("SENTRY_DSN", "SENTRY_ENV")}
        os.environ["SENTRY_DSN"] = "https://public@example.invalid/1"
        os.environ["SENTRY_ENV"] = "production"
        try:
            dsn_present, capture = pa.init_tracing()
            self.assertTrue(dsn_present)
            self.assertIsNone(capture)
            self.assertEqual(
                sentry_sdk.get_client().options["environment"],
                "challenge")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            pa.init_tracing()  # restore local-capture client


if __name__ == "__main__":
    unittest.main()
