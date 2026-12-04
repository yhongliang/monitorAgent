from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app_server import ConnectionError
from dashboard.api import create_app
from dashboard.desktop import Desktop, DesktopRequestRejected, DesktopThreadNotOpen, DesktopUnavailable
from dashboard.models import JobInput
from dashboard.plans import PlanError
from dashboard.project_catalog import read_catalog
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
        self.desktop.interrupt.side_effect = lambda thread_id, turn_id, send: send({"conversationId": thread_id,
                                                                                 "expectedTurnId": turn_id})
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

    def test_project_catalog_keeps_registered_projects_and_current_members(self):
        source = self.root / "source"
        nested = source / "subproject"
        other = self.root / "second-root"
        old = self.root / "historical"
        for path in (nested, other, old):
            path.mkdir(parents=True)
        projects = [{"id": "workspace", "name": "Workspace", "roots": [{"path": str(path)} for path in (source, other)]},
                    {"id": "nested", "name": "Nested", "roots": [{"path": str(nested)}]},
                    {"id": "empty", "name": "Empty", "roots": []}]
        threads = [{"id": name, "cwd": str(cwd), "projectId": project} for name, cwd, project in (
            ("native", source, "workspace"), ("second-root", other, None), ("closest-root", nested, None),
            ("legacy", nested, None), ("removed-project", source, "removed"), ("old-directory", old, None),
            ("unassigned", source, None))]
        assignments = {"legacy": {"projectKind": "local", "projectId": "legacy-workspace"}}
        with patch("dashboard.project_catalog.AppServer") as server, patch(
                "dashboard.project_catalog.desktop_memberships",
                return_value=(assignments, {"legacy-workspace": "workspace"}, {"unassigned"})):
            call = server.return_value.__enter__.return_value.call
            call.side_effect = [{"data": projects[:1], "nextCursor": "next"}, {"data": projects[1:]}, {"data": threads}]
            catalog = read_catalog("fake-codex")
        server.assert_called_once_with("fake-codex", experimental_api=True)
        self.assertEqual([project["id"] for project in catalog["projects"]], ["workspace", "nested", "empty"])
        self.assertEqual({thread["id"]: thread["project_id"] for thread in catalog["sessions"]},
                         {"native": "workspace", "second-root": "workspace", "closest-root": "nested",
                          "legacy": "workspace"})
        self.assertTrue(call.call_args.args[1]["currentAccountOnly"])

    def test_http_dispatch_and_interrupt_same_desktop_turn_even_during_quota_outage(self):
        app = create_app(self.root / "api", start_scheduler=False, thread_reader=self.candidates,
                         guard_options={"desktop": self.transport, "quota_reader": self.quota})
        with TestClient(app, base_url="http://127.0.0.1") as client:
            base = "/api/session-guards"
            target = base + f"/{self.thread}"
            self.assertEqual(client.post(target + "/start-turn", json={"prompt": "continue"}).status_code, 404)
            enrolled = client.post(base, json={"thread_id": self.thread, "resume_on_quota": False})
            self.assertFalse(enrolled.json()["resume_on_quota"])
            self.assertEqual(client.post(target + "/start-turn", json={"prompt": "  "}).status_code, 422)
            started = client.post(target + "/start-turn", json={"prompt": "continue"})
            self.assertEqual((started.status_code, started.json()["turn_id"], started.json()["status"]),
                             (200, "accepted", "confirming"))
            self.assertEqual(self.desktop.resume.call_args.args[:2], (self.thread, "continue"))

            self.state["threadRuntimeStatus"] = {"type": "active"}
            self.state["turns"] = [{"turnId": "accepted", "status": "inProgress"}]
            self.quota.side_effect = ConnectionError("quota service unavailable")
            self.assertEqual(client.post(target + "/interrupt-turn", json={"turn_id": "previous"}).status_code, 409)
            self.desktop.interrupt.assert_not_called()
            stopped = client.post(target + "/interrupt-turn", json={"turn_id": "accepted"})
            self.assertEqual((stopped.status_code, stopped.json()["status"]), (200, "confirming"))
            self.assertEqual(self.desktop.interrupt.call_args.args[0], self.thread)

    def test_live_preflight_does_not_enroll_or_interrupt_running_session(self):
        app = create_app(self.root / "api", start_scheduler=False, thread_reader=self.candidates,
                         guard_options={"desktop": self.transport, "quota_reader": self.quota})
        self.state.update(threadRuntimeStatus={"type": "active"}, turns=[{"turnId": "live", "status": "inProgress"}])
        with TestClient(app, base_url="http://127.0.0.1") as client:
            base = "/api/session-guards"
            result = client.get(base + f"/{self.thread}/live-status")
            self.assertEqual(result.status_code, 200)
            self.assertEqual((result.json()["running"], result.json()["turn_id"], result.json()["interruptible"]),
                             (True, "live", True))
            self.assertEqual(client.get(base).json(), [])
        self.quota.assert_not_called()
        self.desktop.send.assert_not_called()

    def test_only_confirms_stop_after_desktop_reports_target_ended(self):
        self.guards.enroll(self.thread, resume_on_quota=True)
        self.state["threadRuntimeStatus"] = {"type": "active"}
        self.state["turns"] = [{"turnId": "live", "status": "inProgress"}]
        self.assertTrue(self.tick()["interruptible"])
        self.guards.control(self.thread, turn_id="live")
        self.assertEqual(self.tick()["status"], "confirming")
        self.state["threadRuntimeStatus"] = {"type": "idle"}
        self.state["turns"][0]["status"] = "interrupted"
        result = self.tick(manager=self.new_manager())
        self.assertEqual((result["status"], result["turn_id"], result["enabled"]), ("interrupted", "live", False))
        self.desktop.resume.assert_not_called()
        with self.assertRaisesRegex(PlanError, "已出现其他回合"):
            self.guards.control(self.thread, prompt="continue the original task", turn_id="stale")
        self.guards.control(self.thread, prompt="continue the original task", turn_id="live")
        self.assertEqual(self.desktop.resume.call_args.args[:2], (self.thread, "continue the original task"))

    def test_lost_stop_receipt_recovers_controls_when_same_turn_is_still_running(self):
        self.guards.enroll(self.thread)
        self.state.update(threadRuntimeStatus={"type": "active"}, turns=[{"turnId": "live", "status": "inProgress"}])

        def lost_receipt(thread, turn, send):
            send({"conversationId": thread, "expectedTurnId": turn})
            raise DesktopUnavailable("Simulate lost stop receipt")

        self.desktop.interrupt.side_effect = lost_receipt
        self.assertTrue(self.guards.control(self.thread, turn_id="live")["uncertain"])
        recovered = self.new_manager().reconcile(self.thread)
        self.assertEqual((recovered["status"], recovered["turn_id"]), ("running", "live"))
        self.assertTrue(recovered["interruptible"])
        self.assertFalse(recovered["uncertain"])
        self.desktop.interrupt.assert_called_once()
        self.desktop.resume.assert_not_called()

    def test_protocol_rejection_preserves_stop_control_without_creating_unresolved_request(self):
        self.guards.enroll(self.thread)
        self.state.update(threadRuntimeStatus={"type": "active"}, turns=[{"turnId": "live", "status": "inProgress"}])

        def rejected(thread, turn, send):
            send({"conversationId": thread, "expectedTurnId": turn})
            raise DesktopRequestRejected("版本不兼容")

        self.desktop.interrupt.side_effect = rejected
        with self.assertRaisesRegex(PlanError, "版本不兼容"):
            self.guards.control(self.thread, turn_id="live")
        row = self.guards.list()[0]
        self.assertFalse(row["uncertain"])
        self.assertTrue(row["interruptible"])

    def test_desktop_interrupt_protocol_routes_exact_turn_and_handles_a_no_op(self):
        desktop = Desktop()
        desktop.owner = "owner"
        desktop.stream_version = 13
        send = Mock()
        with patch.object(desktop, "request", return_value={"result": {"ok": True, "interruptedTurnId": "live"}}) as request:
            desktop.interrupt(self.thread, "live", send)
            request.assert_called_once_with("thread-follower-interrupt-turn",
                                            {"conversationId": self.thread, "mode": "user-stop", "expectedTurnId": "live"},
                                            4, "owner", send=send)
            request.return_value = {"result": {"ok": True, "interruptedTurnId": None}}
            with self.assertRaises(DesktopRequestRejected):
                desktop.interrupt(self.thread, "live", send)

    def test_no_auto_dispatch_when_opted_out_and_unknown_manual_result_not_replayed(self):
        self.guards.enroll(self.thread, resume_on_quota=False)
        self.assertEqual(self.tick()["status"], "attention")
        self.desktop.resume.assert_not_called()
        self._new_turn = None
        failed = self.guards.control(self.thread, prompt="verify the result")
        self.assertTrue(failed["uncertain"])
        newer = self.new_manager()
        with self.assertRaisesRegex(PlanError, "指令仍在确认"):
            newer.control(self.thread, prompt="verify the result")
        self.desktop.resume.assert_called_once()
        self.state["turns"] = [{"turnId": "visible", "status": "completed"}]
        newer.reconcile(self.thread)
        self.assertFalse(newer.list()[0]["uncertain"])

    def test_loads_unopened_history_thread_and_still_checks_account_goal_and_approvals(self):
        self.guards.enroll(self.thread, resume_on_quota=False)
        self.quota.return_value["account"] = "another-account"
        with self.assertRaisesRegex(PlanError, "账户"):
            self.guards.control(self.thread, prompt="continue")
        self.quota.return_value["account"] = "account"
        self.state["threadGoal"] = {"status": "active"}
        with self.assertRaisesRegex(PlanError, "原生 Goal"):
            self.guards.control(self.thread, prompt="continue")
        self.state.pop("threadGoal")
        self.state["requests"] = [{"method": "item/commandExecution/requestApproval"}]
        with self.assertRaisesRegex(PlanError, "待处理"):
            self.guards.control(self.thread, prompt="continue")
        self.desktop.resume.assert_not_called()
        self.state["requests"] = []
        self.desktop.snapshot.side_effect = [DesktopThreadNotOpen(), self.state]
        self.guards.thread_opener = Mock()
        with patch("dashboard.session_guards.time.sleep"):
            result = self.guards.control(self.thread, prompt="send to the original thread")
        self.assertEqual(result["turn_id"], "accepted")
        self.guards.thread_opener.assert_called_once_with(self.thread)
