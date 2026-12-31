import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard.analytics import analyze, event, snapshot
from dashboard.api import create_app
from dashboard.models import JobInput
from dashboard.store import Store


class AnalyticsTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / "统计 目录")
        self.store.initialize()
        self.job = JobInput(title="任务甲", cwd=str(self.root), prompt="secret prompt", resume_until_complete=True)
        self.key = self.store.create(self.job, 1, start=True)["id"]

    def test_runs_and_redacted_trace(self):
        self.store.claim(2)
        for at, kind, details in [
            (3, "waiting_for_quota", {"quota": {"weekly": {"usedPercent": 100}, "account": "secret"}}),
            (5, "verifying_quota", {}), (6, "agent_route", {"agent": "agy"}),
            (7, "relay_started", {}), (10, "relay_finished", {"valid": True}),
            (11, "waiting_for_quota", {}), (13, "relay_review", {"review": "started"}),
            (13, "running", {"turn_id": "secret"}), (14, "running", {}),
            (15, "manual_check", {"review": "unconfirmed"}),
        ]:
            self.store.progress(self.key, at, kind, "secret", details)
        self.store.finish(self.key, 16, "attention", "secret")
        self.store.action(self.key, "start", 17)
        self.store.claim(18)
        self.store.finish(self.key, 20, "error", "secret")
        self.store.action(self.key, "start", 21)
        self.store.claim(22)
        self.store.progress(self.key, 23, "relay_review", "secret", {"review": "started"})
        self.store.progress(self.key, 24, "completed", "secret", {"review": "passed"})
        self.store.finish(self.key, 25, "completed", "secret")
        with TestClient(create_app(self.store.directory, start_scheduler=False),
                        base_url="http://127.0.0.1") as client:
            response = client.get("/api/analytics")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("secret", response.text)
            task, = response.json()["tasks"]
        self.assertEqual(task["id"], self.key)
        self.assertEqual(task["counts"], dict(runs=3, success=1, failure=1, codex=1, agy=1, reports=1,
                                              reviews=2, reviewed=1, first_pass=0, passed=1, rework=1))
        self.assertEqual((task["seconds"], task["wait"], task["samples"]), (19, 6, 3))
        self.assertEqual(task["events"][2]["weekly"], 100)
        self.assertEqual(task["events"][-1]["id"], self.store.events(self.key, 1)[0]["id"])

    def test_restart_and_open_runs_have_no_duration(self):
        self.assertEqual(snapshot(self.store)["tasks"], [])
        self.store.claim(10)
        self.store.progress(self.key, 12, "waiting_for_quota", "", {})
        self.store.recover(100)
        self.store.claim(101)
        task, = snapshot(self.store)["tasks"]
        self.assertEqual(task["counts"], {"runs": 2})
        self.assertEqual(task["samples"], 0)

    def test_clock_change_and_unknown_relay_outcome(self):
        items = [event(1, 10, "monitoring", {}), event(2, 11, "relay_started", {}),
                 event(3, 5, "finished", {"state": "attention"})]
        task = analyze("id", "title", items)
        self.assertEqual(task["samples"], 0)
        self.assertEqual(task["counts"]["unknown_reports"], 1)
        self.assertNotIn("failure", task["counts"])

    def test_old_and_incomplete_records(self):
        events = [event(i, i, kind, {}) for i, kind in enumerate(
            ["monitoring", "relay_started", "relay_finished", "relay_review", "running"])]
        counts = analyze("id", "title", events)["counts"]
        self.assertEqual(counts["unknown_reports"], 1)
        self.assertEqual(counts["legacy_reviews"], 1)
        self.assertNotIn("codex", counts)
        self.assertNotIn("reports", counts)

    def test_first_pass_and_failed_acceptance(self):
        events = [event(1, 1, "monitoring", {}), event(2, 2, "relay_review", {"review": "started"}),
                  event(3, 3, "completed", {"review": "passed"}),
                  event(4, 4, "verification", {"result": "failed"}),
                  event(5, 5, "finished", {"state": "completed"})]
        counts = analyze("id", "title", events)["counts"]
        self.assertEqual((counts["first_pass"], counts["success"], counts["rework"]), (1, 1, 1))

    def test_bad_journal_isolated(self):
        self.store.claim(10)
        directory = self.store.directory / "batches"
        directory.mkdir()
        for i, content in enumerate(["{", json.dumps({"tasks": [{"events": []}]})]):
            (directory / f"{i}.json").write_text(content, encoding="utf-8")
        result = snapshot(self.store)
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["tasks"][0]["id"], self.key)

    def test_analytics_unavailable_does_not_block_claim(self):
        with TestClient(create_app(self.store.directory, start_scheduler=False),
                        base_url="http://127.0.0.1") as client:
            with patch("dashboard.analytics.snapshot", side_effect=RuntimeError("secret")):
                response = client.get("/api/analytics")
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("secret", response.text)
                self.assertEqual(self.store.claim(10)[0], self.key)
