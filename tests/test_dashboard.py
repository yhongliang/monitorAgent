from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from dashboard.api import create_app
from dashboard.models import JobInput, Schedule, next_window
from dashboard.store import Store
from dashboard.scheduler import Scheduler
from monitor import DEFAULTS, MONITOR_PAUSED, RunControl, State, supervise


def stamp(value):
    return datetime.fromisoformat(value + "+08:00").timestamp()


class DashboardTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = {"title": "夜间回归测试", "cwd": str(self.root), "prompt": "模拟任务"}
        self.store = Store(self.root / "state")

    def test_relay_budget_round_trip(self):
        app = create_app(self.store.directory, start_scheduler=False)
        limits = dict(max_relays=3, max_stalled_relays=2, task_minutes=180, routing_type="docs")
        with TestClient(app, base_url="http://127.0.0.1") as client:
            payload = self.data | limits | {"antigravity": True}
            response = client.post("/api/jobs?start=true", json=payload)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(client.post("/api/jobs", json=self.data | {"routing_type": "docs"}).status_code, 422)
            config = self.store.claim(time.time())[1]
            for key, value in limits.items():
                self.assertEqual(response.json()["limits"][key], value)
                self.assertEqual(config[key], value)
                self.assertEqual(client.post("/api/jobs", json=payload | {key: -1}).status_code, 422)

    def test_routing_events_and_live_relay_state(self):
        self.store.initialize()
        job = JobInput(**self.data, antigravity=True, routing_type="docs", resume_until_complete=True)
        job_id = self.store.create(job, time.time(), start=True)["id"]
        self.store.claim(time.time())
        scheduler = Scheduler(self.store, "unused")
        scheduler.observe(job_id, "waiting_for_quota", "检查额度", {"quota": {"short": {"usedPercent": None}}})
        scheduler.observe(job_id, "agent_route", "文档任务 · 达到分流阈值", {"agent": "agy", "routing_type": "docs"})
        self.assertEqual(self.store.events(job_id, 1)[0]["details"]["agent"], "agy")
        scheduler.observe(job_id, "relay_started", "接力开始", {})
        self.assertEqual(self.store.job(job_id)["codex_state"], "relay")
        self.store.recover(time.time())
        self.assertEqual(self.store.job(job_id)["monitor_state"], "attention")

    def test_project_job_can_be_created_and_queued_atomically(self):
        app = create_app(self.store.directory, start_scheduler=False)
        with patch("dashboard.api.validate_project") as validate, TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.post("/api/jobs?start=true", json=self.data | {"codex_project_id": "selected"})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["monitor_state"], "queued")
            self.assertEqual(response.json()["codex_project_id"], "selected")
            self.assertEqual(self.store.claim(time.time())[1]["codex_project_id"], "selected")
            validate.assert_called_once_with("codex", "selected", str(self.root))

    def test_overnight_window_uses_previous_day_when_already_open(self):
        schedule = Schedule(mode="daily", start="23:00", end="07:00")
        active = next_window(schedule, stamp("2026-12-01T02:00"))
        self.assertEqual(active, (stamp("2026-11-30T23:00"), stamp("2026-12-01T07:00")))
        future = next_window(schedule, stamp("2026-12-01T07:00"))
        self.assertEqual(future, (stamp("2026-12-01T23:00"), stamp("2026-12-02T07:00")))

    def test_continuous_quota_wait_recovers_without_replaying_ambiguous_dispatch(self):
        self.store.initialize()
        now = stamp("2026-11-30T22:00")
        job = self.store.create(JobInput(**self.data, resume_until_complete=True), now)["id"]
        self.store.action(job, "start", now)
        self.assertEqual(self.store.claim(now)[0], job)
        self.store.progress(job, now, "waiting_for_quota", "wait", {"thread_id": "known"})
        checkpoint = self.store.directory / "jobs" / ".monitor-state" / f"{job}.local.json.json"
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps({"thread_id": "known", "dispatch": None}), encoding="utf-8")
        self.store.recover(now + 5)
        self.assertEqual(self.store.claim(now + 5)[0], job)
        checkpoint.write_text(json.dumps({"thread_id": "known", "dispatch": {"previous_turn": "prior"}}), encoding="utf-8")
        self.store.recover(now + 10)
        self.assertEqual(self.store.job(job)["monitor_state"], "attention")
        self.assertIsNone(self.store.claim(now + 10))

    def test_scheduler_recovers_queued_work_but_marks_in_flight_for_review(self):
        self.store.initialize()
        now = stamp("2026-11-30T22:00")
        payload = JobInput.model_validate(self.data)
        first = self.store.create(payload, now)
        second = self.store.create(payload, now + 1)
        self.store.action(first["id"], "start", now + 2)
        self.store.action(second["id"], "start", now + 3)
        self.assertEqual(self.store.claim(now + 4)[0], first["id"])
        self.assertIsNone(self.store.claim(now + 5))
        self.store.recover(now + 6)
        recovered = self.store.job(first["id"])
        self.assertEqual((recovered["monitor_state"], recovered["codex_state"]), ("attention", "unknown"))
        self.assertEqual(self.store.claim(now + 7)[0], second["id"])

    def test_window_expiry_pauses_work_then_reschedules_daily_task(self):
        self.store.initialize()
        start = stamp("2026-11-30T23:00")
        end = stamp("2026-12-01T07:00")
        schedule = Schedule(mode="daily", start="23:00", end="07:00")
        job = self.store.create(JobInput(**self.data, schedule=schedule), start - 120)
        self.store.advance(start + 1)
        self.assertEqual(self.store.claim(start + 1)[0], job["id"])
        self.assertTrue(self.store.should_stop(job["id"], end))
        self.store.advance(end)
        self.assertEqual(self.store.job(job["id"])["monitor_state"], "pausing")
        self.store.finish(job["id"], end + 1, "paused", "已暂停")
        next_job = self.store.job(job["id"])
        self.assertEqual(next_job["monitor_state"], "scheduled")
        self.assertEqual(datetime.fromisoformat(next_job["next_start_at"]).timestamp(),
                         stamp("2026-12-01T23:00"))

    def test_once_missed_while_asleep_and_future_queue_is_not_launched(self):
        self.store.initialize()
        now = stamp("2026-11-30T22:00")
        schedule = Schedule(mode="once", at="2026-11-30T23:00", duration_minutes=20)
        job = self.store.create(JobInput(**self.data, schedule=schedule), now)
        self.store.advance(stamp("2026-12-01T07:00"))
        self.assertIsNone(self.store.claim(stamp("2026-12-01T07:00")))
        self.assertEqual(self.store.job(job["id"])["monitor_state"], "attention")
        self.assertEqual(self.store.events(job["id"], 1)[0]["kind"], "window_missed")

    def test_quota_errors_keep_the_last_confirmed_snapshot(self):
        self.store.initialize()
        self.store.save_quota(100, data={"available_reset_cards": 3})
        original = self.store.quota()
        self.store.save_quota(160, error="临时无法连接")
        self.assertEqual(self.store.quota(), original | {"error": "临时无法连接"})

    def test_pause_stops_before_quota_or_turn_dispatch(self):
        job = DEFAULTS | {"cwd": str(self.root), "prompt": "不会发出的测试提示"}
        state = State(self.root / "run.json", job)
        control = RunControl(Mock(), should_stop=lambda: True)
        server = Mock()
        server.call.return_value = {"account": {"type": "chatgpt"}}
        self.assertEqual(supervise(server, job, state, control), MONITOR_PAUSED)
        server.call.assert_called_once_with("account/read", {"refreshToken": False})

    def test_api_validation_persistence_and_cross_origin_controls(self):
        app = create_app(self.store.directory, start_scheduler=False)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            self.assertEqual(client.get("/api/jobs", headers={"host": "outside.invalid"}).status_code, 400)
            blocked = client.post("/api/jobs", json=self.data, headers={"origin": "http://localhost"})
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(client.post("/api/jobs", data=self.data).status_code, 415)
            self.assertEqual(client.post("/api/jobs", json=self.data | {"cwd": "."}).status_code, 422)
            disabled = client.post("/api/jobs", json=self.data | {"max_auto_resets": 1})
            self.assertEqual(disabled.status_code, 422)
            self.assertIn("自动兑换重置卡已关闭", disabled.json()["detail"][0]["msg"])
            response = client.post("/api/jobs", json=self.data, headers={"origin": "http://127.0.0.1"})
            self.assertEqual(response.status_code, 201)
            job = response.json()
            self.assertNotIn("prompt", job)
            self.assertEqual(job["monitor_state"], "draft")
            path = f"/api/jobs/{job['id']}"
            updated = client.patch(path + "/schedule", json={"mode": "daily", "start": "23:00", "end": "07:00"})
            self.assertEqual(updated.json()["monitor_state"], "scheduled")
            self.assertEqual(client.post(path + "/actions/start", json={}).json()["monitor_state"], "queued")
            self.assertEqual(client.post(path + "/actions/start", json={}).status_code, 409)
            self.assertEqual(client.post(path + "/actions/pause", json={}).json()["monitor_state"], "paused")
            self.assertEqual(client.get(path + "/events").json()[0]["kind"], "pause")

        with TestClient(app, base_url="http://127.0.0.1") as client:
            self.assertEqual(client.get("/api/jobs").json()[0]["monitor_state"], "paused")

    def test_existing_job_requires_a_session_id_instead_of_a_project_path(self):
        app = create_app(self.store.directory, start_scheduler=False)
        data = self.data | {"prompt": None, "allow_detached_resume": True}
        thread_id = uuid4()
        with TestClient(app, base_url="http://127.0.0.1") as client:
            invalid = client.post("/api/jobs", json=data | {"thread_id": str(self.root)})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual(invalid.json()["detail"][0]["loc"], ["body", "thread_id"])
            self.assertEqual(client.get("/api/jobs").json(), [])

            saved = client.post("/api/jobs", json=data | {"thread_id": str(thread_id).upper()})
            self.assertEqual(saved.status_code, 201)
            self.assertEqual(saved.json()["thread_id"], str(thread_id))

    def test_retry_request_is_passed_only_for_the_matching_queue_entry(self):
        app = create_app(self.store.directory, start_scheduler=False)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            job = client.post("/api/jobs", json=self.data).json()["id"]
            path = f"/api/jobs/{job}/actions/start"
            payload = {"retry_interrupted_turn": str(uuid4())}
            self.assertEqual(client.post(path, json=payload).status_code, 409)
            self.store.progress(job, time.time(), "running", "Startup", {"thread_id": str(uuid4())})
            self.store.finish(job, time.time(), "attention", "Interrupted")
            self.assertEqual(client.post(path, json=payload).status_code, 200)
            self.assertEqual(self.store.claim(time.time())[1]["retry_interrupted_turn"], payload["retry_interrupted_turn"])
            self.store.finish(job, time.time(), "attention", "Interrupted")
            self.assertEqual(client.post(path, json={}).status_code, 200)
            self.assertNotIn("retry_interrupted_turn", self.store.claim(time.time())[1])

    def test_http_queue_pause_and_resume_with_isolated_runner(self):
        in_turn = Event()
        allow_turn_to_finish = Event()
        calls = []

        def fake_runner(_codex, config, control):
            calls.append(config)
            if len(calls) == 1:
                control.observe("approval", "等待模拟审批", {"thread_id": "fixture-thread"})
                in_turn.set()
                self.assertTrue(control.stop.wait(5))
                self.assertTrue(allow_turn_to_finish.wait(5))
                return MONITOR_PAUSED
            control.observe("completed", "模拟任务已完成", {})
            return 0

        def wait_for_state(client, job_id, state):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                for row in client.get("/api/jobs").json():
                    if row["id"] == job_id and row["monitor_state"] == state:
                        return row
                time.sleep(0.025)
            self.fail(f"{job_id} 未进入 {state}")

        app = create_app(self.store.directory, runner=fake_runner, quota_reader=lambda: {
            "short": None, "weekly": None, "available_reset_cards": 3, "allowed": True,
        })
        with TestClient(app, base_url="http://127.0.0.1") as client:
            job = client.post("/api/jobs", json=self.data).json()
            path = f"/api/jobs/{job['id']}"
            client.post(path + "/actions/start", json={}).raise_for_status()
            self.assertTrue(in_turn.wait(5))
            self.assertEqual(wait_for_state(client, job["id"], "monitoring")["codex_state"], "approval")
            client.post(path + "/actions/pause", json={}).raise_for_status()
            self.assertEqual(wait_for_state(client, job["id"], "pausing")["thread_id"], "fixture-thread")
            allow_turn_to_finish.set()
            wait_for_state(client, job["id"], "paused")
            client.post(path + "/actions/start", json={}).raise_for_status()
            self.assertEqual(wait_for_state(client, job["id"], "completed")["codex_state"], "completed")
            self.assertEqual(calls[0], calls[1])


if __name__ == "__main__":
    unittest.main()
