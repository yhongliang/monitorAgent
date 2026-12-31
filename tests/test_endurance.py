"""Offline durability drills. Never start a service, contact a client or change the host clock."""

from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

import monitor
from app_server import ConnectionError, RpcError
from dashboard.analytics import snapshot
from dashboard.models import JobInput, Schedule, next_window
from dashboard.scheduler import Scheduler
from dashboard.store import Store
from test_monitor import rate_limits


def stamp(local):
    return datetime.fromisoformat(local + "+08:00").timestamp()


class EnduranceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "跨夜 验证"
        self.root.mkdir()
        self.store = Store(self.root / "data")
        self.store.initialize()
        self.job = JobInput(title="夜间任务", cwd=str(self.root), prompt="离线测试", resume_until_complete=True)
        self.daily = Schedule(mode="daily", start="23:00", end="07:00")
        self.start = stamp("2026-12-31T23:00")
        self.end = stamp("2027-01-01T07:00")
        self.auth = {"account": {"type": "chatgpt"}}
        self.thread = {"id": "T", "cwd": str(self.root), "modelProvider": "openai", "status": {"type": "idle"}}
        self.config = self.root / "任务.local.json"
        self.config.write_text(json.dumps(self.job.monitor_config()), encoding="utf-8")

    def claim_daily(self):
        self.job.schedule = self.daily
        key = self.store.create(self.job, self.start - 1)["id"]
        self.store.advance(self.start)
        self.assertEqual(self.store.claim(self.start)[0], key)
        return key

    def test_48_hours_two_overnights_sleep_and_restart(self):
        self.job.schedule = self.daily
        key = self.store.create(self.job, self.start - 3600)["id"]
        once = Schedule(mode="once", at="2026-12-31T23:30", duration_minutes=15)
        missed = self.store.create(self.job.model_copy(update={"schedule": once}), self.start - 3600)["id"]
        claims = []
        active = False
        # Five-minute ticks over two days, with two gaps spanning different boundaries.
        for minute in range(-60, 48 * 60 - 60 + 1, 5):
            if -10 <= minute < 90 or 1440 + 450 <= minute < 1440 + 540:
                continue
            now = self.start + minute * 60
            if minute == 120:
                self.store = Store(self.store.directory)
                self.store.initialize()
                self.store.recover(now)
                active = False
            self.store.advance(now)
            if active and self.store.should_stop(key, now):
                self.store.finish(key, now, "paused", "窗口结束")
                active = False
            claimed = self.store.claim(now)
            if claimed:
                self.assertFalse(active)
                self.assertEqual(claimed[0], key)
                self.assertLess(minute % 1440, 480)
                claims.append(minute)
                self.store.progress(key, now, "waiting_for_quota", "等待", {})
                active = True
        self.assertEqual(claims, [90, 120, 1440])
        self.assertEqual(self.store.job(missed)["monitor_state"], "attention")
        self.assertEqual(self.store.job(key)["monitor_state"], "scheduled")
        self.assertEqual(datetime.fromisoformat(self.store.job(key)["next_start_at"]).timestamp(),
                         self.start + 48 * 3600)
        kinds = [e["kind"] for e in self.store.events(key, 100)]
        self.assertEqual(kinds.count("window_closed"), 2)
        self.assertEqual(kinds.count("resumed_after_restart"), 1)
        task, = snapshot(self.store)["tasks"]
        self.assertEqual((task["counts"], task["samples"]), ({"runs": 3}, 2))

    def test_daily_dst_windows_use_local_boundaries(self):
        self.daily.timezone = "America/New_York"
        for local, hours in [("2026-03-08T01:30-05:00", 7), ("2026-11-01T01:30-04:00", 9),
                             ("2026-11-01T01:30-05:00", 9)]:
            with self.subTest(local=local):
                start, end = next_window(self.daily, datetime.fromisoformat(local).timestamp())
                self.assertEqual(end - start, hours * 3600)
                self.assertGreater(next_window(self.daily, end)[0], end)

    def test_manual_pause_survives_sleep_past_window_end(self):
        key = self.claim_daily()
        self.store.action(key, "pause", self.end - 1)
        self.store.advance(self.end + 60)
        self.store.finish(key, self.end + 60, "paused", "手动暂停")
        self.store.advance(self.start + 86400)
        self.assertEqual(self.store.job(key)["monitor_state"], "paused")
        self.assertIsNone(self.store.claim(self.start + 86400))

    def test_window_expires_during_preflight(self):
        key = self.claim_daily()
        now = self.end - 1

        def wake():
            nonlocal now
            now = self.end

        control = monitor.RunControl(Mock(), should_stop=lambda: self.store.should_stop(key, now),
                                     before_dispatch=wake)
        server = Mock()
        server.call.side_effect = [self.auth, rate_limits(short=1, allowed=True), {"thread": self.thread}]
        job = monitor.load_job(self.config)
        state = monitor.State(self.root / "state.json", job)
        with patch("monitor.time.time", side_effect=lambda: now):
            self.assertEqual(monitor.supervise(server, job, state, control), monitor.MONITOR_PAUSED)
        self.assertEqual([c.args[0] for c in server.call.call_args_list], ["account/read", "account/rateLimits/read"])

    def test_restart_without_relay_checkpoint_cannot_repeat_initial_handoff(self):
        self.job.antigravity = True
        key = self.claim_daily()
        self.store.progress(key, self.start, "relay_started", "", {})
        self.store.progress(key, self.start + 1, "relay_finished", "", {"valid": True})
        self.store.recover(self.start + 2)
        self.assertEqual(self.store.job(key)["monitor_state"], "attention")
        self.assertIsNone(self.store.claim(self.start + 2))

    def test_restart_with_damaged_dispatch_marker_stops_before_rpc(self):
        key = self.claim_daily()
        self.store.progress(key, self.start, "waiting_for_quota", "", {})
        path = self.store.directory / "jobs" / ".monitor-state" / f"{key}.local.json.json"
        path.parent.mkdir(parents=True)
        job = monitor.load_job(self.config)
        monitor.State(path, job).save(dispatch={})
        self.store.recover(self.start + 5)
        self.assertEqual(self.store.job(key)["monitor_state"], "attention")
        server = Mock()
        with self.assertRaisesRegex(ValueError, "派发结果未确认"):
            monitor.supervise(server, job, monitor.State(path, job))
        server.call.assert_not_called()

    def test_connection_loss_then_fresh_quota_dispatches_once(self):
        done = {"id": "R", "status": "completed"}
        replies = [self.auth, ConnectionError("offline"), self.auth, RpcError("quota", {"code": -32001}),
                   self.auth, rate_limits(short=20, allowed=True), {"thread": self.thread},
                   {"turn": done}, {"thread": self.thread}, {"data": [done]}, {"goal": None}]
        with patch("monitor.AppServer") as client, patch("monitor.time.sleep") as sleep, \
                patch("relay.handoff") as handoff:
            server = client.return_value.__enter__.return_value
            server.call.side_effect = replies
            self.assertEqual(monitor.run_job("fake", self.config), 0)
            self.assertEqual(sleep.call_args_list, [call(5), call(10)])
            methods = [c.args[0] for c in server.call.call_args_list]
            self.assertEqual(methods.count("account/rateLimits/read"), 3)
            self.assertEqual(methods.count("turn/start"), 1)
            handoff.assert_not_called()

    def test_24_hours_of_quota_wait_with_independent_outages(self):
        now = self.start
        deadline = now + 86400
        outages = [now + hour * 3600 for hour in range(3, 24, 3)]
        backoffs = []
        done = {"id": "R", "status": "completed"}

        def advance(seconds):
            nonlocal now
            if seconds < 900:
                backoffs.append(seconds)
            now += seconds
            self.assertLess(now, deadline + 1800)

        def respond(method, params=None):
            if method == "account/rateLimits/read":
                if outages and now >= outages[0]:
                    outages.pop(0)
                    raise ConnectionError("offline")
                if now < deadline:
                    quota = rate_limits()
                    quota["rateLimits"]["primary"]["resetsAt"] = int(deadline)
                    return quota
                return rate_limits(short=1, allowed=True)
            if method in ("thread/start", "turn/start"):
                self.assertGreaterEqual(now, deadline)
            return {"account/read": self.auth, "thread/start": {"thread": self.thread},
                    "turn/start": {"turn": done}, "thread/read": {"thread": self.thread},
                    "thread/turns/list": {"data": [done]}, "thread/goal/get": {"goal": None}}[method]

        with patch("monitor.AppServer") as client, patch("monitor.time.time", side_effect=lambda: now), \
                patch("monitor.time.sleep", side_effect=advance), patch("monitor.log"):
            server = client.return_value.__enter__.return_value
            server.call.side_effect = respond
            self.assertEqual(monitor.run_job("fake", self.config), 0)
            self.assertFalse(outages)
            self.assertEqual(backoffs[:7], [5] * 7)
            self.assertEqual([c.args[0] for c in server.call.call_args_list].count("turn/start"), 1)

    def test_persistent_outage_exhausts_retries_without_relay(self):
        config = self.job.monitor_config() | {"antigravity": True, "routing_type": "docs"}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        with patch("monitor.AppServer") as client, patch("monitor.time.sleep") as sleep, \
                patch("relay.handoff") as handoff:
            server = client.return_value.__enter__.return_value
            server.call.side_effect = [self.auth, ConnectionError("offline")] * 6
            with self.assertRaisesRegex(ConnectionError, "offline"):
                monitor.run_job("fake", self.config)
            self.assertEqual(sleep.call_args_list, [call(5), call(10), call(20), call(40), call(60)])
            handoff.assert_not_called()
            self.assertEqual(client.call_count, 6)

    def test_restart_rechecks_weekly_limit_then_wakes_outside_window(self):
        key = self.claim_daily()
        self.store.progress(key, self.start, "waiting_for_quota", "等待", {})
        self.store.save_quota(self.start, data={"allowed": True})
        self.store = Store(self.store.directory)
        now = self.start + 3600
        self.store.recover(now)
        claimed, config = self.store.claim(now)
        self.assertEqual(claimed, key)
        scheduler = Scheduler(self.store, "fake")
        control = monitor.RunControl(lambda *args: scheduler.observe(key, *args),
                                     should_stop=lambda: self.store.should_stop(key, now))

        def wake(delay):
            nonlocal now
            self.assertGreater(delay, 0)
            now = self.end + 60
            self.store.advance(now)
            return False

        control.stop.wait = wake
        with patch("monitor.AppServer") as client, patch("monitor.time.time", side_effect=lambda: now):
            server = client.return_value.__enter__.return_value
            server.call.side_effect = [self.auth, rate_limits(short=5, weekly=100, allowed=True)]
            scheduler.run(key, config, control)
            self.assertEqual([c.args[0] for c in server.call.call_args_list],
                             ["account/read", "account/rateLimits/read"])
        self.assertEqual(self.store.quota()["data"]["weekly"]["usedPercent"], 100)
        self.assertEqual(self.store.job(key)["monitor_state"], "scheduled")
        self.assertIsNone(self.store.claim(now))

    def test_ack_lost_then_scheduler_restart_blocks_replay(self):
        key = self.claim_daily()
        scheduler = Scheduler(self.store, "fake")
        control = monitor.RunControl(lambda *args: scheduler.observe(key, *args))
        with patch("monitor.AppServer") as client, patch("monitor.time.time", return_value=self.start + 10), \
                self.assertLogs("dashboard.scheduler", level="ERROR"):
            server = client.return_value.__enter__.return_value
            server.call.side_effect = [self.auth, rate_limits(short=5, allowed=True), {"thread": self.thread},
                                       ConnectionError("lost acknowledgement")]
            scheduler.run(key, self.job.monitor_config(), control)
            self.store = Store(self.store.directory)
            self.store.recover(self.start + 30)
            self.assertEqual(self.store.job(key)["monitor_state"], "attention")
            self.assertIsNone(self.store.claim(self.start + 30))
            path = scheduler.write_config(key, self.job.monitor_config())
            with self.assertRaisesRegex(ValueError, "派发结果未确认"):
                monitor.run_job("fake", path)
            self.assertEqual([c.args[0] for c in server.call.call_args_list].count("turn/start"), 1)
