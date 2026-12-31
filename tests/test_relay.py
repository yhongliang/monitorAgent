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
import relay_memory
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
        self.assertEqual(self.state.data["memory"]["accepted"], ["R1"])
        self.assertEqual(self.state.data["memory"]["verified_turn"], "R")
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
        self.assertFalse(data["memory"]["rounds"][-1]["report_ok"])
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

    def test_unrelated_turn_cannot_approve_after_restart(self):
        relay.baseline(self.job, self.state)
        self.state.save(thread_id="T", review_pending=True, review_turn="original")
        for expected in ("original", None):
            with self.subTest(expected=expected):
                self.state.save(expected_turn=expected, expected_deadline=NOW + 120)
                server = Mock()
                server.call.side_effect = [self.auth, *self.read(self.done), self.result("RELAY_VERIFIED")]
                state = monitor.State(self.state.path, self.job)
                self.assertEqual(monitor.supervise(server, self.job, state), 2)
                self.assertTrue(state.data["review_pending"])
                self.assertFalse(state.data.get("finished"))

    def test_legacy_review_must_have_acknowledged_turn(self):
        relay.baseline(self.job, self.state)
        self.state.save(thread_id="T", review_pending=True)
        for expected, code in ((None, 2), ("R", 0)):
            self.state.save(expected_turn=expected, expected_deadline=NOW + 120)
            server = Mock()
            server.call.side_effect = [self.auth, *self.read(self.done), self.result("RELAY_VERIFIED")]
            self.assertEqual(monitor.supervise(server, self.job, self.state), code)

    def test_commentary_and_malformed_messages_cannot_approve(self):
        for extra in ({"phase": "commentary"}, {"text": None}, {"text": "RELAY_VERIFIED\n还有问题"}):
            result = self.result("RELAY_VERIFIED")
            result["thread"]["turns"][0]["items"][0].update(extra)
            server = Mock()
            server.call.return_value = result
            self.assertFalse(relay.verified(server, "T", "R"))

    def test_head_drift_during_handoff_leaves_checkpoint(self):
        def commit(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                            "commit", "--allow-empty", "-qm", "unexpected"], cwd=self.repo, check=True)
            return "done", True

        with patch("relay.executable", return_value="agy"), patch("relay.invoke", side_effect=commit):
            with self.assertRaisesRegex(ValueError, "HEAD"):
                relay.handoff(self.job, self.state, "initial", None, Mock())
        state = monitor.State(self.state.path, self.job)
        self.assertTrue(state.data["relay_active"])
        with self.assertRaisesRegex(ValueError, "未确认"):
            monitor.supervise(Mock(), self.job, state)

    def test_subprocess_exit_preserves_partial_changes_and_requests_review(self):
        import sys
        run = subprocess.run
        client = self.root / "模拟 client.py"
        client.write_text(
            "import os, sys, pathlib\n"
            "assert '--sandbox' in sys.argv and '实现搜索' in sys.argv[-1]\n"
            "assert 'GEMINI_API_KEY' not in os.environ\n"
            "pathlib.Path('部分变更.txt').write_text('partial', encoding='utf-8')\n"
            "os._exit(9)\n", encoding="utf-8")

        def launch(argv, **kwargs):
            if argv[0] == "fake-agy":
                argv = [sys.executable, str(client), *argv[1:]]
            return run(argv, **kwargs)

        with patch("relay.executable", return_value="fake-agy"), patch.dict(os.environ, GEMINI_API_KEY="test"), \
                patch("relay.subprocess.run", side_effect=launch):
            relay.handoff(self.job, self.state, "initial", None, Mock())
        state = monitor.State(self.state.path, self.job)
        self.assertEqual((self.repo / "部分变更.txt").read_text(encoding="utf-8"), "partial")
        self.assertTrue(state.data["review_pending"])
        self.assertFalse(state.data["relay_active"])
        self.assertIn("非正常退出", state.data["handoff"])
        server = Mock()
        server.call.side_effect = [self.auth, rate_limits(), self.ok, {"thread": self.thread},
                                   {"turn": self.done}, *self.read(self.done), self.result("RELAY_VERIFIED")]
        with patch("relay.handoff", side_effect=AssertionError("duplicate")), patch("monitor.time.sleep"):
            self.assertEqual(monitor.supervise(server, self.job, state), 0)
        self.assertEqual(state.data["review_turn"], "R")

    def test_second_quota_interruption_rebinds_review(self):
        relay.baseline(self.job, self.state)
        self.state.save(thread_id="T", relay_marker="initial", review_turn="F", review_pending=True,
                        limit_marker="F", retry_after=NOW - 1)
        server = Mock()
        server.call.side_effect = [
            self.auth, *self.read(self.failed), rate_limits(), *self.read(self.failed), self.ok,
            {"thread": self.thread}, *self.read(self.failed), {"turn": self.done},
            *self.read(self.failed)[:2], *self.read(self.done), self.result("RELAY_VERIFIED"),
        ]
        with patch("relay.executable", return_value="agy"), patch("monitor.time.time", return_value=NOW), \
                patch("monitor.time.sleep"), patch("relay.invoke", return_value=("第二次交接", True)) as agy:
            self.assertEqual(monitor.supervise(server, self.job, self.state), 0)
        agy.assert_called_once()
        state = monitor.State(self.state.path, self.job)
        self.assertEqual(state.data["relay_marker"], "F")
        self.assertEqual(state.data["review_turn"], "R")
        self.assertFalse(state.data["review_pending"])
        self.assertTrue(state.data["finished"])

    def test_relay_budget_persists_and_still_allows_codex(self):
        self.job["max_relays"] = 1
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", return_value=("ok", True)) as invoke:
            relay.handoff(self.job, self.state, "initial", None, Mock())
            state = monitor.State(self.state.path, self.job)
            state.save(thread_id="T", review_turn="F", limit_marker="F", retry_after=NOW - 1)
            server = Mock()
            server.call.side_effect = [
                self.auth, *self.read(self.failed), rate_limits(), *self.read(self.failed), self.ok,
                {"thread": self.thread}, *self.read(self.failed), {"turn": self.done},
                *self.read(self.done), self.result("RELAY_VERIFIED"),
            ]
            with patch("monitor.time.time", return_value=NOW):
                self.assertEqual(monitor.supervise(server, self.job, state), 0)
            invoke.assert_called_once()
            self.assertEqual(state.data["relay_count"], 1)
            self.assertTrue(state.data["finished"])

    def test_no_change_budget_tracks_content_across_restarts(self):
        self.job["max_stalled_relays"] = 2
        def work(*args):
            if invoke.call_count in (2, 4):
                (self.repo / "进度.txt").write_text(str(invoke.call_count), encoding="utf-8")
            return "ok", True
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", side_effect=work) as invoke:
            for index, expected in enumerate([1, 0, 1, 0, 1, 2, 2]):
                state = monitor.State(self.state.path, self.job)
                relay.handoff(self.job, state, str(index), None, Mock())
                self.assertEqual(state.data["stalled_relays"], expected)
            self.assertEqual(invoke.call_count, 6)
            self.assertEqual(state.data["relay_count"], 6)

    def test_task_deadline_limits_wait_and_survives_reboot(self):
        self.job["task_minutes"] = 1
        clock = [NOW]
        server = Mock()
        server.call.side_effect = [self.auth, rate_limits(), rate_limits()]
        def advance(seconds):
            self.assertEqual(seconds, 60)
            clock[0] += seconds
        with patch("monitor.time.time", side_effect=lambda: clock[0]), patch("monitor.time.sleep", side_effect=advance), \
                patch("relay.executable", return_value=None):
            self.assertEqual(monitor.supervise(server, self.job, self.state), 2)
            reloaded = monitor.State(self.state.path, self.job)
            self.assertEqual(reloaded.data["budget_start"], NOW)
            server.call.side_effect = [self.auth]
            self.assertEqual(monitor.supervise(server, self.job, reloaded), 2)
            self.assertNotIn("relay_count", reloaded.data)

    def test_timeout_consumes_attempt_before_confirmation(self):
        self.job["max_relays"] = 1
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", side_effect=OSError):
            with self.assertRaises(ValueError):
                relay.handoff(self.job, self.state, "initial", None, Mock())
        state = monitor.State(self.state.path, self.job)
        self.assertTrue(state.data["relay_active"])
        self.assertTrue(relay.blocked(self.job, state))

    def test_adaptive_delay_across_midnight(self):
        midnight = 86400 * 22000
        quota = {"short": None, "weekly": None}
        self.assertEqual([monitor.next_quota_delay(quota, midnight, 30, n) for n in range(6)],
                         [30, 60, 120, 240, 300, 300])
        quota.update(short={"usedPercent": 100, "resetsAt": midnight},
                     weekly={"usedPercent": 100, "resetsAt": midnight + 100})
        self.assertEqual(monitor.next_quota_delay(quota, midnight - 10, 30, 5), 112)
        quota["short"]["usedPercent"] = 1
        self.assertEqual(monitor.next_quota_delay(quota, midnight + 10, 30, 5), 92)

    def test_check_cli_only_reads_version_and_flags(self):
        with patch("relay.executable", return_value="agy"), patch("relay.subprocess.run") as run:
            run.side_effect = [Mock(stdout="v1", stderr=""),
                               Mock(stdout="-p, --print --sandbox --output-format --print-timeout", stderr="")]
            self.assertEqual(relay.check_cli()["version"], "v1")
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["--version", "--help"])

    def test_cli_budget_validation(self):
        config = self.root / "job.json"
        for key, maximum in relay.BUDGET_LIMITS.items():
            for value in (-1, maximum + 1, True, 1.5):
                config.write_text(json.dumps(self.job | {key: value}))
                with self.assertRaisesRegex(ValueError, key):
                    monitor.load_job(config)

    def test_missing_percentage_waits_without_dispatch(self):
        for value in (None, False, "100"):
            window = {"usedPercent": value, "resetsAt": NOW + 10}
            quota = {"allowed": True, "short": window, "weekly": {"usedPercent": 1}}
            self.assertFalse(monitor.permits_work(quota))
            self.assertFalse(relay.exhausted(quota))
            self.assertEqual(monitor.next_quota_delay(quota, NOW, 30, 1), 60)

    def test_expired_budget_does_not_interrupt_completed_review(self):
        self.job["task_minutes"] = 1
        relay.baseline(self.job, self.state)
        self.state.save(thread_id="T", review_pending=True, review_turn="R", budget_start=NOW - 61)
        server = Mock()
        server.call.side_effect = [self.auth, *self.read(self.done), self.result("RELAY_VERIFIED")]
        with patch("monitor.time.time", return_value=NOW):
            self.assertEqual(monitor.supervise(server, self.job, self.state), 0)
        self.assertTrue(self.state.data["finished"])

    def test_shared_memory_survives_restart_and_preserves_original(self):
        prompt = "实现搜索\r\n\r\n验收：中文\r\n验收：中文\r\n验收：支持空格"
        self.job["prompt"] = prompt
        state = monitor.State(self.state.path, self.job)
        message = json.dumps({"changes": "重复日志\n" * 3000 + "完成搜索",
                              "claimed_met": ["R3", "R2", "R99", "R3"],
                              "tests": [{"command": "python -m unittest", "result": "失败"}],
                              "blockers": "缺依赖", "next": "补测"})
        def work(*args):
            (self.repo / "新增 文件.txt").write_text("测试", encoding="utf-8")
            return message, True
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", side_effect=work) as run:
            relay.handoff(self.job, state, "initial", None, Mock())
            state = monitor.State(state.path, self.job)
            info = state.data["memory"]
            self.assertEqual(info["source"]["prompt"], prompt)
            self.assertEqual(list(info["source"]["requirements"]), ["R1", "R3", "R4", "R5"])
            self.assertNotIn("accepted", info)
            row = info["rounds"][0]
            self.assertEqual(row["claimed_met"], ["R3"])
            self.assertEqual(row["tests"][0]["result"], "失败")
            self.assertEqual(row["paths"], ["新增 文件.txt"])
            self.assertEqual(row["changes"], "重复日志\n完成搜索")
            for initial in (False, True):
                text = relay.instructions(self.job, state, initial)
                self.assertIn(prompt, text)
                self.assertIn("缺依赖", text)
                self.assertEqual(text.count("重复日志"), 1)
            relay.handoff(self.job, state, "F", None, Mock())
            self.assertIn("补测", run.call_args.args[-1])
            self.assertEqual([r["marker"] for r in state.data["memory"]["rounds"]], ["initial", "F"])

    def test_memory_mismatch_requires_review(self):
        relay.baseline(self.job, self.state)
        for changes in ({"continuation": "修改范围"}, {"prompt": "新要求"}):
            with self.assertRaisesRegex(ValueError, "复核"):
                monitor.State(self.state.path, self.job | changes)
        self.state.data["memory"]["source"]["requirements"].clear()
        with self.assertRaisesRegex(ValueError, "复核"):
            relay.baseline(self.job, self.state)

    def test_legacy_and_long_reports(self):
        self.state.save(handoff="旧报告\n" * 900, review_pending=True, base="abc")
        self.assertEqual(relay.instructions(self.job, self.state, False).count("旧报告"), 1)
        for number in range(5):
            summary = str(number) + "开头" + "x" * 12000 + "尾部"
            relay.finish_handoff(self.job, self.state, summary, True)
        history = relay_memory.context(self.job, self.state.data)
        self.assertLessEqual(len(history), 3802)
        self.assertNotIn("1开头", history)
        self.assertIn("4开头", history)
        self.assertIn("尾部", history)
        self.assertEqual(len(self.state.data["memory"]["rounds"]), 5)

    def test_unknown_fields_do_not_confirm_success(self):
        for ok in (True, False):
            message = '{"accepted":true,"claimed_met":"R1","tests":[{"command":"test","result":true}]}'
            row = relay_memory.claims(message, ok, {"R1": 1})
            self.assertEqual(row["claimed_met"], [])
            self.assertIsNone(row["blockers"])
            self.assertIsNone(row["tests"][0]["result"] if ok else row["tests"])

    def test_windows_argv_preserves_full_task(self):
        self.job["prompt"] = '😀" ' * 4000
        with patch("relay.subprocess.run", return_value=Mock(returncode=1)) as run, patch("relay.os.name", "nt"):
            relay.invoke("C:/工具 目录/agy.exe", self.job, "abc", "😀" * 12000)
        args = run.call_args.args[0]
        self.assertLess(len(subprocess.list2cmdline(args).encode("utf-16-le")), 65534)
        self.assertTrue(args[-1].endswith(self.job["prompt"]))

    def test_routing_cli_compatibility(self):
        config = self.root / "job.json"
        for routing in monitor.ROUTING_TYPES:
            config.write_text(json.dumps(self.job | {"routing_type": routing}), encoding="utf-8")
            self.assertEqual(monitor.load_job(config)["routing_type"], routing)
        config.write_text('{"prompt":"test"}', encoding="utf-8")
        self.assertEqual(monitor.load_job(config)["routing_type"], "off")
        for fields in ({"routing_type": "other"}, {"routing_type": []},
                       {"antigravity": False, "routing_type": "tests"}):
            config.write_text(json.dumps(self.job | fields), encoding="utf-8")
            with self.assertRaises(ValueError):
                monitor.load_job(config)

    def test_routing_boundaries_and_unknown_quota(self):
        job = self.job | {"routing_type": "tests"}
        quota = {"short": {"usedPercent": 5}, "weekly": {"usedPercent": 90}, "allowed": True}
        self.assertEqual(monitor.route_agent(job, quota)[0], "agy")
        self.assertEqual(monitor.route_agent(job, quota, verifying=True)[0], "wait")
        self.assertEqual(monitor.route_agent(job, quota, eligible=False)[0], "codex")
        self.assertEqual(monitor.route_agent(job, quota, initial=False)[0], "codex")
        self.assertEqual(monitor.route_agent(job | {"routing_type": "off"}, quota)[0], "codex")
        for value in (None, False, -1, 101, "100", float("nan")):
            invalid = quota | {"short": {"usedPercent": value}, "weekly": {"usedPercent": 100}}
            self.assertEqual(monitor.route_agent(job, invalid)[0], "wait")
        full = quota | {"weekly": {"usedPercent": 100}}
        self.assertEqual(monitor.route_agent(job, full, eligible=False)[0], "wait")
        self.assertEqual(monitor.route_agent(job | {"routing_type": "review"}, full)[0], "wait")

    def test_early_route_once_then_codex_verifies(self):
        job = self.job | {"routing_type": "docs"}
        low = rate_limits(short=90, allowed=True)
        server = Mock()
        server.call.side_effect = [self.auth, low, low, {"thread": self.thread}, {"turn": self.done},
                                   *self.read(self.done), self.result("RELAY_VERIFIED")]
        events = []
        control = monitor.RunControl(lambda kind, msg, data: events.append((kind, msg, data)))
        with patch("relay.executable", return_value="agy"), patch("relay.invoke", return_value=("ok", True)) as run:
            self.assertEqual(monitor.supervise(server, job, self.state, control), 0)
        run.assert_called_once()
        details = {kind: data for kind, _, data in events}
        self.assertTrue(details["relay_finished"]["valid"])
        self.assertEqual(details["completed"]["review"], "passed")
        routes = [(msg, data) for kind, msg, data in events if kind == "agent_route"]
        self.assertEqual([data["agent"] for msg, data in routes], ["agy", "codex"])
        self.assertIn("90%", routes[0][0])
        self.assertEqual(self.state.data["memory"]["verified_turn"], "R")
        self.assertEqual(self.state.data["relay_marker"], "initial")

    def test_review_waits_without_relay_and_deduplicates_reason(self):
        server = Mock()
        server.call.side_effect = [self.auth, rate_limits(), rate_limits(), self.ok,
                                   {"thread": self.thread}, {"turn": self.done}, *self.read(self.done)]
        observe = Mock()
        control = monitor.RunControl(observe)
        with patch.object(control.stop, "wait"), patch("relay.handoff", side_effect=AssertionError):
            self.assertEqual(monitor.supervise(server, self.job | {"routing_type": "review"},
                                                self.state, control), 0)
        routes = [call.args[2]["agent"] for call in observe.call_args_list if call.args[0] == "agent_route"]
        self.assertEqual(routes, ["wait", "codex"])

    def test_early_route_missing_cli_falls_back_without_review(self):
        server = Mock()
        low = rate_limits(short=94, allowed=True)
        server.call.side_effect = [self.auth, low, low, {"thread": self.thread},
                                   {"turn": self.done}, *self.read(self.done)]
        with patch("relay.executable", return_value=None) as find:
            self.assertEqual(monitor.supervise(server, self.job | {"routing_type": "tests"}, self.state), 0)
        find.assert_called_once()
        self.assertNotIn("relay_count", self.state.data)
        self.assertNotIn("review_pending", self.state.data)

    def test_offline_comparison(self):
        from compare_routes import compare
        with patch("relay.invoke", side_effect=AssertionError), patch("monitor.AppServer", side_effect=AssertionError):
            data = compare()
        self.assertEqual(data["changed"], 3)
        self.assertEqual(data["counts"]["baseline"], {"codex": 5, "agy": 2, "wait": 2})
        self.assertEqual(data["counts"]["routed"], {"codex": 3, "agy": 3, "wait": 3})
        self.assertTrue(all(row[key]["reason"] for row in data["tasks"] for key in ("baseline", "routed")))
