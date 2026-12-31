import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from dashboard.models import JobInput
import monitor
import relay
from test_monitor import rate_limits, NOW


class RelayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "示例 project"
        self.repo.mkdir()
        for args in (["init", "-q"], ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                    "commit", "-qm", "base", "--allow-empty"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True)
        self.job = monitor.DEFAULTS | dict(cwd=str(self.repo), prompt="实现搜索", antigravity=True)
        self.state = monitor.State(self.root / "state.json", self.job)
        self.thread = {"id": "T", "modelProvider": "openai", "cwd": str(self.repo),
                       "status": {"type": "idle"}}
        self.auth = {"account": {"type": "chatgpt"}}
        self.failed = {"id": "F", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}
        self.done = {"id": "R", "status": "completed"}
        self.ok = rate_limits(short=10, allowed=True)

    def read(self, turn):
        return [{"thread": self.thread}, {"data": [turn]}, {"goal": None}]

    def result(self, text):
        return {"thread": {"turns": [self.done | {"items": [{"type": "agentMessage", "text": text}]}]}}

    def test_interruption_recheck_resume_review(self):
        relay.baseline(self.job, self.state)
        self.state.save(thread_id="T", limit_marker="F", retry_after=NOW - 1)
        server = Mock()
        server.call.side_effect = [
            self.auth, *self.read(self.failed), rate_limits(), *self.read(self.failed), rate_limits(),
            *self.read(self.failed), self.ok, {"thread": self.thread}, *self.read(self.failed),
            {"turn": self.done}, *self.read(self.done), self.result("已测试\nRELAY_VERIFIED"),
        ]
        def work(*args):
            (self.repo / "new.py").write_text("pass")
            return "新增搜索", True
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", side_effect=work) as agy, \
                patch("monitor.time.time", return_value=NOW), patch("monitor.time.sleep"):
            self.assertEqual(monitor.supervise(server, self.job, self.state), 0)
        agy.assert_called_once()
        calls = [c.args[1] for c in server.call.call_args_list if c.args[0] == "turn/start"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["threadId"], "T")
        self.assertIn("新增搜索", calls[0]["input"][0]["text"])
        self.assertTrue(self.state.data["finished"])
        self.assertFalse(self.state.data["review_pending"])

    def test_initial_exhaustion_requires_explicit_review(self):
        server = Mock()
        server.call.side_effect = [self.auth, rate_limits(), self.ok, {"thread": self.thread},
                                   {"turn": self.done}, *self.read(self.done), self.result("缺少依赖")]
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", return_value=("完成", True)):
            self.assertEqual(monitor.supervise(server, self.job, self.state), 2)
        self.assertTrue(self.state.data["review_pending"])
        self.assertFalse(self.state.data.get("finished"))

    def test_timeout_is_not_replayed(self):
        with patch("relay.executable", return_value="agy"), \
                patch("relay.invoke", side_effect=subprocess.TimeoutExpired("agy", 60)):
            with self.assertRaises(ValueError):
                relay.handoff(self.job, self.state, "initial", None, Mock())
        reloaded = monitor.State(self.state.path, self.job)
        with self.assertRaisesRegex(ValueError, "派发结果未确认"):
            monitor.supervise(Mock(), self.job, reloaded)

    def test_recover_ambiguous_handoff(self):
        config = self.root / "job.json"
        config.write_text(json.dumps(self.job))
        path = self.root / ".monitor-state" / "job.json.json"
        path.parent.mkdir()
        state = monitor.State(path, self.job)
        relay.baseline(self.job, state)
        state.save(relay_active=True, relay_marker="initial")
        self.assertEqual(monitor.recover_relay(config), 0)
        data = monitor.State(path, self.job).data
        self.assertTrue(data["review_pending"])
        self.assertFalse(data["relay_active"])
        self.assertEqual(data["relay_marker"], "initial")
        with self.assertRaises(ValueError):
            monitor.recover_relay(config)

    def test_workspace_lock(self):
        with monitor.workspace_lock(self.job):
            with self.assertRaises(ValueError):
                with monitor.workspace_lock(self.job):
                    self.fail("duplicate writer")

    def test_git_guard(self):
        (self.repo / "user.txt").write_text("work")
        with self.assertRaisesRegex(ValueError, "干净"):
            relay.baseline(self.job, self.state)

    def test_argv_env_and_invalid_result(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test", "MONITOR_PLANNER_API_KEY": "test"}), \
                patch("relay.subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout=json.dumps({"status": "SUCCESS", "response": "ok"}))
            self.assertEqual(relay.invoke("agy", self.job, "abc"), ("ok", True))
            self.assertIn("--sandbox", run.call_args.args[0])
            self.assertNotIn("GEMINI_API_KEY", run.call_args.kwargs["env"])
            self.assertNotIn("MONITOR_PLANNER_API_KEY", run.call_args.kwargs["env"])
            run.return_value.stdout = "invalid"
            self.assertFalse(relay.invoke("agy", self.job, "abc")[1])

    def test_missing_cli_falls_back(self):
        with patch("relay.executable", return_value=None):
            relay.handoff(self.job, self.state, "initial", None, Mock())
        self.assertEqual(self.state.data["relay_marker"], "initial")
        self.assertFalse(self.state.data.get("review_pending"))

    def test_opt_in_and_config_roundtrip(self):
        job = JobInput(title="test", cwd=str(self.repo), prompt="test")
        self.assertFalse(job.antigravity)
        job.antigravity = True
        path = self.root / "job.json"
        path.write_text(json.dumps(job.monitor_config()))
        self.assertTrue(monitor.load_job(path)["antigravity"])
        path.write_text(json.dumps({"prompt": None, "thread_id": "x",
                                    "allow_detached_resume": True, "antigravity": True}))
        with self.assertRaises(ValueError):
            monitor.load_job(path)

    def test_unknown_quota_does_not_trigger(self):
        self.assertFalse(relay.exhausted({"short": None, "weekly": None}))
        self.assertTrue(relay.exhausted({"short": None, "weekly": {"usedPercent": 100}}))
