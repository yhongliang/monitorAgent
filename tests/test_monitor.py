import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_server import RpcError
from monitor import (
    DEFAULTS, State, dispatch_turn, limits, load_job, lock_job, next_quota_delay,
    permits_work, read_thread, supervise,
)


NOW = 2_000_000_000


def rate_limits(short=100, weekly=70, allowed=False, cards=3):
    return {
        "rateLimits": {
            "limitId": "codex",
            "primary": {"windowDurationMins": 300, "usedPercent": short, "resetsAt": NOW + 3000},
            "secondary": {"windowDurationMins": 10080, "usedPercent": weekly, "resetsAt": NOW + 5000},
        },
        "accountId": "account",
        "ordinaryUsageAllowed": allowed,
        "rateLimitResetCredits": {"availableCount": cards},
    }


class MonitorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name).resolve()
        self.path = self.cwd / "state.json"
        self.job = DEFAULTS | {
            "cwd": str(self.cwd), "thread_id": "thread", "max_auto_resets": 1,
        }

    def quota(self, **kwargs):
        return limits(Mock(**{"call.return_value": rate_limits(**kwargs)}))

    def test_wait_for_both_windows_and_backend_permission(self):
        self.assertEqual(next_quota_delay(self.quota(weekly=100), NOW + 4600, 30), 402)
        self.assertFalse(permits_work(self.quota(short=12, allowed=None)))
        self.assertFalse(permits_work(self.quota(short=12, weekly=100, allowed=True)))
        self.assertTrue(permits_work(self.quota(short=12, allowed=True)))

    def test_legacy_pending_reset_waits_for_manual_review(self):
        job = self.job | {"thread_id": None, "prompt": "尚未派发"}
        state = State(self.path, job)
        pending = {"account": "account", "params": {"idempotencyKey": "old-request"}}
        state.save(pending_reset=pending)
        server = Mock()
        server.call.return_value = {"account": {"type": "chatgpt"}}
        self.assertEqual(supervise(server, job, state), 2)
        self.assertEqual(State(self.path, job).data["pending_reset"], pending)
        server.call.assert_called_once_with("account/read", {"refreshToken": False})

    def test_ambiguous_dispatch_never_sends_a_duplicate(self):
        state = State(self.path, self.job)
        state.save(dispatch={"previous_turn": "prior"})
        server = Mock()
        with self.assertRaisesRegex(ValueError, "派发结果未确认"):
            supervise(server, self.job, state)
        server.call.assert_not_called()

    def test_goal_restoration_uses_native_dispatcher(self):
        server = Mock()
        thread = {"id": "thread", "modelProvider": "openai", "cwd": str(self.cwd),
                  "status": {"type": "idle"}}
        server.call.side_effect = [
            {"thread": thread}, {"thread": thread}, {"data": [{"id": "prior"}]},
            {"goal": {"status": "usageLimited"}}, {"goal": {"status": "active"}},
        ]
        state = State(self.path, self.job)
        dispatch_turn(server, self.job, state, "thread", "prior", "usageLimited")
        server.call.assert_called_with("thread/goal/set", {"threadId": "thread", "status": "active"})
        self.assertNotIn("turn/start", [call.args[0] for call in server.call.call_args_list])
        self.assertEqual(state.data["resumes"], 1)

    def test_new_thread_dispatches_before_it_has_persisted_history(self):
        server = Mock(**{"call.return_value": {"turn": {"id": "first"}}})
        job = self.job | {"thread_id": None, "prompt": "initial objective"}
        state = State(self.path, job)
        dispatch_turn(server, job, state, "new-thread", None, None, fresh=True)
        server.call.assert_called_once()
        method, params = server.call.call_args.args
        self.assertEqual(method, "turn/start")
        self.assertEqual(params["input"][0]["text"], "initial objective")
        self.assertEqual(state.data["thread_id"], "new-thread")
        self.assertEqual(state.data["expected_turn"], "first")

    def test_reads_latest_turn_from_legacy_thread_storage(self):
        server = Mock()
        thread = {"id": "thread", "status": {"type": "idle"}}
        turns = [{"id": "first"}, {"id": "latest"}]
        server.call.side_effect = [
            {"thread": thread},
            RpcError("thread/turns/list", {"code": -32603, "message": "list_turns is not supported yet"}),
            {"thread": thread | {"turns": turns}},
        ]
        _, turn = read_thread(server, "thread")
        self.assertEqual(turn["id"], "latest")

    def test_waits_for_newly_acknowledged_rollout_to_be_persisted(self):
        state = State(self.path, self.job)
        state.save(expected_turn="acknowledged", expected_deadline=NOW + 120)
        thread = {"id": "thread", "modelProvider": "openai", "cwd": str(self.cwd),
                  "status": {"type": "idle"}}
        server = Mock()
        server.call.side_effect = [
            {"account": {"type": "chatgpt"}},
            RpcError("thread/read", {"code": -32603, "message": "rollout at session.jsonl is empty"}),
            {"thread": thread}, {"data": [{"id": "acknowledged", "status": "completed"}]}, {"goal": None},
        ]
        with patch("monitor.time.time", return_value=NOW), patch("monitor.time.sleep") as sleep:
            self.assertEqual(supervise(server, self.job, state), 0)
        sleep.assert_called_once_with(2)
        self.assertNotIn("turn/start", [call.args[0] for call in server.call.call_args_list])
        self.assertTrue(State(self.path, self.job).data["finished"])

    def test_legacy_card_budget_waits_for_natural_quota_and_resumes_same_thread(self):
        server = Mock()
        sent = []
        reads = 0
        sleep = Mock()
        turn = {"id": "prior", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}
        thread = {"id": "thread", "modelProvider": "openai", "cwd": str(self.cwd),
                  "status": {"type": "idle"}}

        def call(method, params=None):
            nonlocal reads
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            if method in ("thread/read", "thread/resume"):
                return {"thread": thread}
            if method == "thread/turns/list":
                return {"data": [turn]}
            if method == "thread/goal/get":
                return {"goal": None}
            if method == "account/rateLimits/read":
                reads += 1
                if reads == 1:
                    return rate_limits()
                return rate_limits(short=0, allowed=True)
            if method == "turn/start":
                self.assertGreaterEqual(reads, 2)
                sent.append(params)
                turn.update(id="resumed", status="completed", error=None)
                return {"turn": turn}
            self.fail(f"unexpected method {method}")

        server.call.side_effect = call
        with patch("monitor.time.sleep", sleep), patch("monitor.time.time", side_effect=[NOW, NOW + 1000, NOW + 1000]):
            self.assertEqual(supervise(server, self.job, State(self.path, self.job)), 0)
        sleep.assert_called_once_with(900)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["threadId"], "thread")
        self.assertEqual(sent[0]["input"][0]["text"], self.job["continuation"])
        self.assertTrue(State(self.path, self.job).data["finished"])

    def test_existing_session_requires_explicit_connection_or_detached_choice(self):
        config = self.cwd / "job.local.json"
        config.write_text(json.dumps({"thread_id": "thread"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "接管现有线程需要 socket"):
            load_job(config)

    def test_second_runner_cannot_lock_same_job(self):
        lock = self.cwd / "job.lock"
        with lock_job(lock), self.assertRaisesRegex(ValueError, "已有一个监测进程"):
            with lock_job(lock):
                self.fail("second process acquired the lock")


if __name__ == "__main__":
    unittest.main()
