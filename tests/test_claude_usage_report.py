"""Synthetic-only acceptance tests; never read real Claude records."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "claude_usage_report.py"
SPEC = importlib.util.spec_from_file_location("claude_usage_report", SCRIPT)
usage_report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(usage_report)
KST = timezone(timedelta(hours=9))
FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


class UsageReportTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".harness-tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=str(scratch))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 10, 15, 12, tzinfo=KST)

    def record(self, identifier="response", timestamp="2026-10-14T15:01:00Z", model="claude-test", **extra):
        value = {"type": "assistant", "timestamp": timestamp, "message": {
            "id": identifier, "model": model, "content": [{"text": "PRIVATE_BODY_SENTINEL"}],
            "usage": dict(zip(FIELDS, [10, 20, 30, 40]))}}
        value.update(extra)
        return value

    def write_records(self, relative, records):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return path

    def collect(self, days=2):
        return usage_report.collect_report(self.root, days, self.now)

    def test_duplicate_ids_and_request_fallback(self):
        first = self.record(requestId="request-one")
        fallback = self.record(None, requestId="request-one")
        second = self.record(None, requestId="request-two")
        self.write_records("project/session.jsonl", [first, first, fallback, second, second])
        report = self.collect()
        self.assertEqual(report["totals"]["main"], dict(zip(FIELDS, [20, 40, 60, 80])))

    def test_cross_file_duplicate_keeps_first_stream_and_latest_maximum(self):
        self.write_records("project/a.jsonl", [self.record(requestId="request")])
        larger = self.record(None, requestId="request", model="larger")
        larger["message"]["usage"]["output_tokens"] = 120
        self.write_records("project/b.jsonl", [larger])
        tied = self.record(timestamp="2026-10-14T14:59:59Z", model="tied")
        tied["message"]["usage"]["output_tokens"] = 120
        self.write_records("project/a/subagents/agent.jsonl", [tied])
        report = self.collect()
        self.assertEqual(report["totals"]["main"], dict(zip(FIELDS, [10, 20, 30, 120])))
        self.assertEqual(report["totals"]["subagent"], dict.fromkeys(FIELDS, 0))
        self.assertEqual(list(report["models"]), ["tied"])
        self.assertEqual(list(report["daily"]), ["2026-10-14"])
        self.assertEqual([row["session"] for row in report["top_sessions"]], ["project/a"])

    def test_workflow_subagents_exclude_symlinked_directories(self):
        self.write_records("project/session/subagents/workflows/wf/agent-one.jsonl", [self.record("one")])
        source = self.write_records("fixture/agent-two.jsonl", [self.record("two")])
        link = self.root / "project/session/subagents/workflows/link"
        link.symlink_to(source.parent.resolve(), target_is_directory=True)
        report = self.collect()
        self.assertEqual(report["totals"]["subagent"]["output_tokens"], 40)
        self.assertIn("project/session", [row["session"] for row in report["top_sessions"]])

    def test_invalid_utf8_skips_only_the_broken_row(self):
        path = self.write_records("project/session.jsonl", [self.record("first")])
        with path.open("ab") as stream:
            stream.write(b'{"type":"assistant","broken":"\xff"}\n')
            stream.write(json.dumps(self.record("last")).encode("utf-8") + b"\n")
        report = self.collect()
        self.assertEqual(report["totals"]["main"]["output_tokens"], 80)
        self.assertEqual(report["skipped_invalid_records"], 1)

    def test_progressive_output_uses_selected_rows_usage_and_date(self):
        records = []
        for output, timestamp in ((5, "2026-10-13T15:00:00Z"),
                                  (40, "2026-10-14T14:59:59Z"),
                                  (120, "2026-10-14T15:00:00Z")):
            record = self.record(timestamp=timestamp, model="model-{}".format(output))
            record["message"]["usage"] = dict(zip(FIELDS, [output, 2, 3, output]))
            records.append(record)
        self.write_records("project/session/subagents/agent.jsonl", records)
        report = self.collect()
        expected = dict(zip(FIELDS, [120, 2, 3, 120]))
        self.assertEqual(report["totals"]["subagent"], expected)
        self.assertEqual(list(report["daily"]), ["2026-10-15"])
        self.assertEqual(report["daily"]["2026-10-15"]["subagent"], expected)
        self.assertEqual(list(report["models"]), ["model-120"])
        self.assertEqual(report["top_sessions"][0]["total_tokens"], 245)

    def test_request_id_maximum_and_last_tie(self):
        records = []
        for output, timestamp in ((120, "2026-10-13T15:00:00Z"),
                                  (120, "2026-10-14T15:00:00Z"),
                                  (5, "2026-10-14T15:01:00Z")):
            record = self.record(None, timestamp=timestamp, requestId="request")
            record["message"]["usage"]["output_tokens"] = output
            records.append(record)
        self.write_records("project/session.jsonl", records)
        report = self.collect()
        self.assertEqual(report["totals"]["main"]["output_tokens"], 120)
        self.assertEqual(list(report["daily"]), ["2026-10-15"])

    def test_period_filter_applies_to_selected_row(self):
        first = self.record(timestamp="2026-10-14T15:00:00Z")
        last = self.record(timestamp="2026-10-15T15:00:00Z")
        last["message"]["usage"]["output_tokens"] = 120
        self.write_records("project/session.jsonl", [first, last])
        self.assertEqual(self.collect()["totals"]["main"], dict.fromkeys(FIELDS, 0))

    def test_main_workers_models_sessions_and_ratio(self):
        self.write_records("project/session.jsonl", [self.record()])
        self.write_records("project/session/subagents/agent.jsonl", [self.record("worker", model="worker-model"), self.record("worker", model="worker-model")])
        self.write_records("project/orphan/subagents/agent.jsonl", [self.record("orphan")])
        self.write_records("project/ignored/deeper.jsonl", [self.record()])
        report = self.collect()
        self.assertEqual(report["totals"]["main"]["input_tokens"], 10)
        self.assertEqual(report["totals"]["subagent"]["input_tokens"], 20)
        self.assertEqual(report["models"]["worker-model"]["subagent"]["output_tokens"], 40)
        self.assertEqual(report["models"]["worker-model"]["main"]["output_tokens"], 0)
        self.assertEqual(report["top_sessions"][0]["session"], "project/session")
        self.assertEqual(report["top_sessions"][0]["total_tokens"], 200)
        self.assertEqual(report["ratio"]["main_to_subagent"], 0.5)

    def test_period_filter_and_kst_midnight(self):
        self.write_records("project/session.jsonl", [
            self.record("old", "2026-10-13T14:59:59Z"),
            self.record("start", "2026-10-13T15:00:00Z"),
            self.record("today", "2026-10-14T15:00:00Z"),
            self.record("future", "2026-10-15T15:00:00Z"),
            self.record("user", type="user"),
            {"type": "assistant", "message": {"content": "PRIVATE_BODY_SENTINEL"}},
        ])
        report = self.collect()
        self.assertEqual(list(report["daily"]), ["2026-10-14", "2026-10-15"])
        self.assertEqual(report["totals"]["main"]["input_tokens"], 20)
        self.assertEqual(self.collect(1)["totals"]["main"]["input_tokens"], 10)

    def test_body_never_emitted_in_text_or_json(self):
        path = self.write_records("project/session.jsonl", [self.record()])
        with path.open("a", encoding="utf-8") as stream:
            stream.write("INVALID_PRIVATE_BODY_SENTINEL\n")
        for flag in ([], ["--json"]):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(usage_report.main(["--root", str(self.root), "--days", "100000"] + flag), 0)
            self.assertNotIn("PRIVATE_BODY_SENTINEL", stdout.getvalue() + stderr.getvalue())
            if flag:
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["totals"]["main"]["input_tokens"], 10)

    def test_top_ten_missing_fields_and_empty_ratio(self):
        self.assertIsNone(self.collect()["ratio"]["main_to_subagent"])
        for number in range(12):
            record = self.record(str(number))
            record["message"]["usage"] = {"input_tokens": number}
            self.write_records("project/session{:02d}.jsonl".format(number), [record])
        report = self.collect()
        self.assertEqual(len(report["top_sessions"]), 10)
        self.assertEqual(report["top_sessions"][0]["total_tokens"], 11)
        self.assertEqual(report["totals"]["main"]["output_tokens"], 0)
        with self.assertRaises(ValueError):
            self.collect(0)


if __name__ == "__main__":
    unittest.main()
