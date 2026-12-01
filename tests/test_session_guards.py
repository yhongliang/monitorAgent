from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import MagicMock, Mock
from uuid import uuid4

from fastapi.testclient import TestClient

from app_server import ConnectionError
from dashboard.api import create_app
from dashboard.desktop import DesktopUnavailable
from dashboard.models import JobInput
from dashboard.plans import PlanError
from dashboard.session_guards import SessionGuards
from dashboard.store import JobConflict, Store


class SessionGuardTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.thread = str(uuid4())
        self.store = Store(self.root / "control")
        self.store.initialize()
        self.state = {"id": self.thread, "hostId": "local", "ephemeral": False, "cwd": str(self.root),
                      "resumeState": "resumed", "requests": [], "threadRuntimeStatus": {"type": "idle"},
                      "turns": [{"turnId": "before", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}]}
        self.desktop = Mock(owner="desktop", revision=0)
        self.desktop.snapshot.side_effect = lambda _id: deepcopy(self.state)
        self._new_turn = "accepted"

        def resume(thread_id, _note, _message_id, send):
            self.assertEqual(thread_id, self.thread)
            send({"threadId": thread_id})
            if self._new_turn is None:
                raise DesktopUnavailable("Simulate lost acknowledgement")
            return self._new_turn

        self.desktop.resume.side_effect = resume
        self.transport = MagicMock()
        self.transport.return_value.__enter__.return_value = self.desktop
        self.candidates = Mock(return_value={self.root: {self.thread: {"name": "Selected task"}}})
        self.reset = int(time.time()) + 600
        self.quota = Mock(return_value={"account": "account", "allowed": True, "blocked_type": None,
                                        "short": {"usedPercent": 0, "resetsAt": self.reset},
                                        "weekly": {"usedPercent": 20, "resetsAt": self.reset + 500}})
        self.guards = self.new_manager()

    def new_manager(self):
        return SessionGuards(self.store, "fake-codex", desktop=self.transport, thread_reader=self.candidates,
                             quota_reader=self.quota)

    def tick(self, manager=None):
        with self.store.connect(write=True) as con:
            con.execute("UPDATE session_guards SET next_check_at=? WHERE enabled=1", (time.time(),))
        (manager or self.guards).tick()
        return self.guards.list()[0]

    def test_active_then_double_window_wait_then_exact_turn_acknowledgement(self):
        registered = self.guards.enroll(self.thread)
        self.assertTrue(registered["enabled"])
        self.assertNotIn("account", registered)
        self.state["threadRuntimeStatus"] = {"type": "active", "activeFlags": []}
        self.assertEqual(self.tick()["status"], "running")
        self.assertEqual(self.quota.call_count, 1)
        self.state["threadRuntimeStatus"] = {"type": "systemError"}
        quota = self.quota.return_value
        quota["allowed"] = False
        quota["short"]["usedPercent"] = quota["weekly"]["usedPercent"] = 100
        waiting = self.tick()
        self.assertEqual(waiting["status"], "quota")
        self.assertGreater(waiting["reset_at"], waiting["updated_at"])
        self.desktop.send.assert_not_called()
        quota["short"]["usedPercent"] = 0
        self.assertEqual(self.tick()["status"], "quota")
        quota["allowed"] = True
        quota["weekly"]["usedPercent"] = 0
        self.assertEqual(self.tick(manager=self.new_manager())["status"], "confirming")
        self.assertEqual(self.tick()["status"], "confirming")
        self.desktop.send.assert_called_once_with({"threadId": self.thread})
        self.state["turns"] = [{"turnId": "accepted", "status": "completed"}]
        done = self.tick()
        self.assertEqual((done["status"], done["resumes"], done["enabled"]), ("finished", 1, False))

    def test_native_goal_waits_for_official_quota_and_tracks_desktop_resume(self):
        self.guards.enroll(self.thread)
        self.state["threadGoal"] = {"status": "usageLimited"}
        self.state["turns"] = []
        self.quota.side_effect = ConnectionError("quota service unavailable")
        waiting = self.tick()
        self.assertEqual((waiting["status"], waiting["enabled"]), ("quota", True))
        self.assertIn("暂未读到", waiting["detail"])

        self.quota.side_effect = None
        quota = self.quota.return_value
        quota["account"] = None
        self.assertIn("账户标识", self.tick()["detail"])
        quota["account"] = "account"
        quota["short"]["usedPercent"] = 100
        waiting = self.tick()
        self.assertEqual(waiting["status"], "quota")
        self.assertGreater(waiting["reset_at"], waiting["updated_at"])

        quota["short"]["usedPercent"] = 10
        ready = self.tick()
        self.assertEqual((ready["status"], ready["enabled"], ready["resumes"]), ("goal_ready", True, 0))
        self.assertIsNone(ready["reset_at"])
        self.desktop.send.assert_not_called()

        self.state["threadGoal"]["status"] = "active"
        self.state["turns"] = [{"turnId": "new", "status": "inProgress"}]
        self.assertEqual(self.tick()["status"], "running")
        self.state["threadGoal"]["status"] = "paused"
        self.assertEqual((self.tick()["status"], self.guards.list()[0]["enabled"]), ("attention", False))

    def test_bound_guard_can_restart_during_quota_outage_and_rejects_account_change(self):
        self.quota.side_effect = ConnectionError("quota service unavailable")
        with self.assertRaisesRegex(PlanError, "首次守护"):
            self.guards.enroll(self.thread)
        self.quota.side_effect = None
        self.guards.enroll(self.thread)
        self.guards.stop(self.thread)

        self.quota.side_effect = ConnectionError("quota service unavailable")
        self.assertTrue(self.guards.enroll(self.thread)["enabled"])
        self.assertEqual(self.tick()["status"], "quota")
        self.quota.side_effect = None
        self.quota.return_value["account"] = "another-account"
        result = self.tick()
        self.assertEqual((result["status"], result["enabled"]), ("attention", False))
        with self.assertRaisesRegex(PlanError, "账户或项目目录已变更"):
            self.guards.enroll(self.thread)
        self.desktop.send.assert_not_called()

    def test_unconfirmed_send_is_not_replayed_after_restart_or_reenrollment(self):
        self.guards.enroll(self.thread)
        self._new_turn = None
        result = self.tick()
        self.assertEqual((result["status"], result["uncertain"]), ("attention", True))
        newer = self.new_manager()
        self.tick(manager=newer)
        self.desktop.send.assert_called_once()
        with self.assertRaisesRegex(PlanError, "发送结果未确认|续跑结果未确认"):
            newer.enroll(self.thread)
        with self.assertRaisesRegex(PlanError, "尚未显示新回合"):
            newer.reconcile(self.thread)
        self.state["turns"] = [{"turnId": "after", "status": "inProgress"}]
        newer.reconcile(self.thread)
        self.assertFalse(newer.list()[0]["uncertain"])
        self.assertEqual(newer.list()[0]["status"], "stopped")
        self.desktop.send.assert_called_once()

    def test_manual_interrupt_approval_and_change_before_send_wait_for_review(self):
        for fields in ({"turns": [{"turnId": "before", "status": "interrupted"}]},
                       {"requests": [{"method": "item/commandExecution/requestApproval"}]}):
            with self.subTest(fields=fields):
                self.guards.enroll(self.thread)
                with_fields = deepcopy(self.state) | fields
                self.desktop.snapshot.side_effect = [with_fields]
                self.assertEqual(self.tick()["status"], "attention")
        self.guards.enroll(self.thread)
        switched = deepcopy(self.state)
        switched["turns"][0]["turnId"] = "different"
        self.desktop.snapshot.side_effect = [self.state, switched]
        self.assertEqual(self.tick()["status"], "connecting")
        self.desktop.send.assert_not_called()

    def test_stop_between_validation_and_send_cancels_dispatch(self):
        self.guards.enroll(self.thread)
        self.desktop.drain.side_effect = lambda: self.guards.stop(self.thread)
        self.assertEqual(self.tick()["status"], "stopped")
        self.desktop.send.assert_not_called()

    def test_regular_scheduler_cannot_enroll_the_guarded_thread_as_a_job(self):
        self.guards.enroll(self.thread)
        with self.assertRaises(JobConflict):
            self.store.create(JobInput(title="Duplicate", cwd=str(self.root), thread_id=self.thread,
                                      allow_detached_resume=True), time.time())

    def test_http_explicit_enrollment_and_stop(self):
        app = create_app(self.root / "api", start_scheduler=False, thread_reader=self.candidates,
                         guard_options={"desktop": self.transport, "quota_reader": self.quota})
        with TestClient(app, base_url="http://127.0.0.1") as client:
            base = "/api/session-guards"
            self.assertEqual(client.get(base).json(), [])
            self.assertEqual(client.get(base + "/candidates").json()[0]["id"], self.thread)
            self.assertEqual(client.post(base, json={"thread_id": str(uuid4())}).status_code, 404)
            self.assertEqual(client.post(base, json={"thread_id": self.thread}).status_code, 201)
            self.assertEqual(client.post(base + f"/{self.thread}/stop", json={}).status_code, 200)
            self.assertEqual(client.get(base).json()[0]["status"], "stopped")
