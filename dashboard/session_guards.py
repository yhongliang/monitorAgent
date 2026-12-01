"""Persistent supervision of explicitly selected Codex Desktop conversations."""

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
from threading import Event, Lock, Thread
import time
import uuid

from app_server import AppServer, ServerError
from dashboard.desktop import Desktop, DesktopError, DesktopUnavailable
from dashboard.models import utc_iso
from dashboard.plans import PlanError, discover_threads
from dashboard.store import json_text
from monitor import CONTINUE, limits, next_quota_delay, permits_work, quota_reset_at


logger = logging.getLogger(__name__)
OBSERVE_INTERVAL = 12
DELIVERY_TIMEOUT = 120


@dataclass(frozen=True)
class Observation:
    status: str
    detail: str
    turn_id: str | None = None
    native_goal: bool = False


def latest_turn(state):
    history = state.get("turnHistory")
    if isinstance(history, dict) and history.get("kind") == "canonical":
        data = history.get("history") or {}
        islands = data.get("islands") or []
        if not islands or islands[-1].get("newerBoundary", {}).get("status") != "exhausted":
            return None
        entries = islands[-1].get("entries") or []
        return (data.get("entitiesByKey") or {}).get(entries[-1].get("value")) if entries else None
    turns = state.get("turns")
    return turns[-1] if isinstance(turns, list) and turns else None


def inspect(state, cwd):
    if (state.get("hostId") != "local" or state.get("ephemeral") is not False or not state.get("cwd")
            or Path(state["cwd"]).resolve() != Path(cwd).resolve()):
        return Observation("attention", "原会话的运行位置或类型无法确认")
    if state.get("resumeState") != "resumed":
        return Observation("connecting", "等待桌面端加载原会话")
    if (not isinstance(state.get("requests"), list) or state["requests"] or state.get("threadGoalResumeConfirmation")
            or state.get("queuedFollowUps") or state.get("unconfirmedTurnSubmissions")):
        return Observation("attention", "原会话有待处理的审批、输入或消息，请在 Codex 核对")
    goal = state.get("threadGoal")
    goal_status = None
    if goal is not None:
        goal_status = goal.get("status") if isinstance(goal, dict) else None
        if goal_status == "complete":
            return Observation("finished", "Codex 已标记原生 Goal 完成")
        if goal_status == "paused":
            return Observation("attention", "原生 Goal 已暂停，请在 Codex 核对")
        if goal_status in ("blocked", "budgetLimited"):
            return Observation("attention", "原生 Goal 遇到阻塞或达到任务预算，请在 Codex 核对")
        if goal_status not in ("active", "usageLimited"):
            return Observation("attention", "无法确认原生 Goal 的状态，请在 Codex 核对")
    runtime = state.get("threadRuntimeStatus") or {}
    turn = latest_turn(state)
    turn_id = turn.get("turnId") if isinstance(turn, dict) else None
    if runtime.get("type") == "active":
        if runtime.get("activeFlags"):
            return Observation("attention", "原会话在等待审批或输入，请在 Codex 处理", turn_id)
        return Observation("running", "原会话正在执行", turn_id)
    if runtime.get("type") not in ("idle", "systemError"):
        return Observation("connecting", "等待桌面端同步原会话状态", turn_id)
    if goal_status == "usageLimited":
        return Observation("quota", "原生 Goal 因 Codex 额度耗尽暂停", turn_id, native_goal=True)
    if not isinstance(turn_id, str) or not turn_id:
        return Observation("attention", "无法核对原会话最新回合的标识")
    status = turn.get("status")
    if status == "inProgress" or (status == "completed" and goal):
        return Observation("running", "原会话仍在执行，等待 Codex 的下一步", turn_id)
    if status == "completed":
        return Observation("finished", "最近一轮已完成，可在 Codex 查看任务结果", turn_id)
    if status == "interrupted":
        return Observation("attention", "最近一轮被手动中断，需要你在 Codex 核对", turn_id)
    error = turn.get("error")
    if status == "failed" and isinstance(error, dict) and error.get("codexErrorInfo") in (
            "usageLimitExceeded", "UsageLimitExceeded"):
        return Observation("quota", "原会话因 Codex 额度耗尽暂停", turn_id)
    return Observation("attention", "原会话因其他原因停止，请在 Codex 检查", turn_id)


def fingerprint(state, observation):
    fields = ("id", "cwd", "latestModel", "latestReasoningEffort", "currentPermissions", "latestThreadSettings",
              "latestCollaborationMode", "threadGoal", "threadGoalResumeConfirmation", "requests", "queuedFollowUps",
              "unconfirmedTurnSubmissions", "threadRuntimeStatus", "resumeState", "environments", "threadAccess")
    data = {name: state.get(name) for name in fields} | {"failed_turn": observation.turn_id}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).digest()


class SessionGuards:
    def __init__(self, store, codex, *, desktop=Desktop, thread_reader=discover_threads, quota_reader=None):
        self.store = store
        self.codex = codex
        self.desktop = desktop
        self.thread_reader = thread_reader
        self.read_quota = quota_reader or self.official_quota
        self.wake = Event()
        self.stopping = Event()
        self.send_lock = Lock()

    def official_quota(self):
        with AppServer(self.codex) as server:
            return limits(server)

    def candidates(self):
        grouped = self.thread_reader(self.codex)
        return [{"id": thread_id, "title": thread["name"], "cwd": str(cwd)}
                for cwd, threads in grouped.items() for thread_id, thread in threads.items()]

    @staticmethod
    def public(row):
        data = json.loads(row["state"])
        details = {key: data.get(key) for key in ("status", "detail", "turn_id", "resumes")}
        return details | {"thread_id": row["thread_id"], "title": row["title"], "cwd": row["cwd"],
                          "enabled": bool(row["enabled"]), "uncertain": bool(data.get("pending")),
                          "next_check_at": utc_iso(row["next_check_at"]), "updated_at": utc_iso(row["updated_at"]),
                          "reset_at": utc_iso(data.get("reset_at"))}

    def list(self):
        with self.store.connect() as con:
            return [self.public(row) for row in con.execute("SELECT * FROM session_guards ORDER BY updated_at DESC")]

    def enroll(self, thread_id):
        target = next((row for row in self.candidates() if row["id"] == thread_id), None)
        if target is None:
            raise PlanError("所选会话在当前 Codex 账户中不可用", 404)
        quota_error = None
        try:
            account = self.read_quota().get("account")
        except (OSError, ServerError, ValueError, KeyError, TypeError) as error:
            quota_error = error
            account = None
        if not isinstance(account, str) or not account:
            account = None
        now = time.time()
        with self.send_lock, self.store.connect(write=True) as con:
            row = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
            if row is not None and (row["cwd"] != target["cwd"] or (account and row["account"] != account)):
                raise PlanError("原托管账户或项目目录已变更，请先在 Codex 核对", 409)
            if row is None and account is None:
                if quota_error is not None:
                    raise PlanError("首次守护需要核对 Codex 账户，官方额度接口暂不可用，请稍后重试",
                                    503) from quota_error
                raise PlanError("Codex 未返回可核对的账户标识，请检查登录状态", 503)
            if row is not None and row["enabled"]:
                return self.public(row)
            previous = json.loads(row["state"]) if row is not None else {}
            if previous.get("pending"):
                raise PlanError("上一次续跑结果未确认，请先在原会话核对", 409)
            if self.managed_job(con, thread_id):
                raise PlanError("该会话已有平台任务负责执行，请先停止该任务的监测", 409)
            state = previous | {"status": "connecting", "detail": "等待核对桌面实时会话", "reset_at": None, "expected": None,
                                "resumes": previous.get("resumes", 0)}
            con.execute("""INSERT INTO session_guards VALUES(?,?,?,?,1,1,?,?,?)
                           ON CONFLICT(thread_id) DO UPDATE SET title=excluded.title,enabled=1,
                               generation=session_guards.generation+1,state=excluded.state,
                               next_check_at=excluded.next_check_at,updated_at=excluded.updated_at""",
                        (thread_id, target["title"], target["cwd"], row["account"] if row else account,
                         json_text(state), now, now))
            saved = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
        self.wake.set()
        return self.public(saved)

    @staticmethod
    def managed_job(con, thread_id):
        return con.execute("""SELECT 1 FROM jobs WHERE thread_id=?
                              AND monitor_state IN ('scheduled','queued','monitoring','pausing') LIMIT 1""",
                           (thread_id,)).fetchone() is not None

    def save(self, con, row, changes, *, enabled=None, next_check=None):
        current = json.loads(row["state"])
        if enabled is None:
            enabled = row["enabled"]
        con.execute("UPDATE session_guards SET state=?,enabled=?,next_check_at=?,updated_at=? WHERE thread_id=?",
                    (json_text(current | changes), enabled, next_check, time.time(), row["thread_id"]))

    def stop(self, thread_id):
        with self.send_lock, self.store.connect(write=True) as con:
            row = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
            if row is None:
                raise PlanError("未找到该会话的守护记录", 404)
            self.save(con, row, {"status": "stopped", "detail": "已停止监控，Codex 中的任务由原会话管理",
                                 "reset_at": None}, enabled=False)
        self.wake.set()

    def reconcile(self, thread_id):
        with self.store.connect() as con:
            row = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
        pending = json.loads(row["state"]).get("pending") if row else None
        if not pending or row["enabled"]:
            raise PlanError("该会话当前没有需要核对的发送", 409)
        try:
            with self.desktop() as desktop:
                snapshot = desktop.snapshot(thread_id)
                current = latest_turn(snapshot)
            eligible = (snapshot.get("hostId") == "local" and snapshot.get("resumeState") == "resumed"
                        and snapshot.get("cwd") and Path(snapshot["cwd"]).resolve() == Path(row["cwd"]).resolve()
                        and isinstance(current, dict) and current.get("turnId")
                        and current["turnId"] != pending["previous_turn"])
        except (DesktopError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise PlanError("暂时无法读取原会话，请在 Codex 打开后再核对", 503) from error
        if not eligible:
            raise PlanError("原会话尚未显示新回合，请先在 Codex 查看并处理原任务", 409)
        with self.send_lock, self.store.connect(write=True) as con:
            saved = self.current(con, row)
            if saved is None or saved["enabled"] or json.loads(saved["state"]).get("pending") != pending:
                raise PlanError("守护状态已变化，请刷新后重试", 409)
            changes = {"pending": None, "last_resumed": pending["previous_turn"], "turn_id": current["turnId"],
                       "status": "stopped", "detail": "原会话已出现新回合。可重新选择会话并授权守护"}
            self.save(con, saved, changes)

    def open(self):
        self.worker = Thread(target=self.run, name="session-guards", daemon=True)
        self.worker.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        self.worker.join(timeout=3)

    def run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("已有会话守护刷新失败")
            self.wake.wait(1)
            self.wake.clear()

    def tick(self):
        with self.store.connect() as con:
            rows = con.execute("SELECT * FROM session_guards WHERE enabled=1 AND next_check_at<=? ORDER BY next_check_at",
                               (time.time(),)).fetchall()
        for row in rows:
            if not self.stopping.is_set():
                self.check(row)

    def current(self, con, row):
        return con.execute("SELECT * FROM session_guards WHERE thread_id=? AND generation=?",
                           (row["thread_id"], row["generation"])).fetchone()

    def publish(self, row, observation, *, delay=OBSERVE_INTERVAL, reset_at=None, cleared=False):
        enabled = observation.status not in ("attention", "finished")
        with self.store.connect(write=True) as con:
            current = self.current(con, row)
            if current is None or not current["enabled"]:
                return
            update = {"status": observation.status, "detail": observation.detail, "turn_id": observation.turn_id,
                      "reset_at": reset_at}
            if cleared:
                update["expected"] = None
            self.save(con, current, update, enabled=enabled, next_check=time.time() + delay if enabled else None)

    def check(self, row):
        thread_id = row["thread_id"]
        state = json.loads(row["state"])
        if state.get("pending"):
            self.publish(row, Observation("attention", "上次续跑的发送结果未确认，请在原会话核对"))
            return
        if state.get("expected") and time.time() >= state["expected"]["deadline"]:
            self.publish(row, Observation("attention", "未等到续跑回合在原会话出现，请在 Codex 核对"))
            return
        try:
            with self.desktop() as desktop:
                snapshot = desktop.snapshot(thread_id)
                decision = inspect(snapshot, row["cwd"])
                expected = (state.get("expected") or {}).get("id")
                if expected and expected != decision.turn_id and decision.status != "attention":
                    self.publish(row, Observation("confirming", "已收到续跑回执，等待原会话显示对应回合", expected))
                    return
                cleared = expected is not None and expected == decision.turn_id
                if decision.status != "quota":
                    self.publish(row, decision, cleared=cleared)
                    return
                if not decision.native_goal and state.get("last_resumed") == decision.turn_id:
                    self.publish(row, Observation("attention", "这次额度中断已有续跑记录，请核对原会话"))
                    return
                try:
                    quota = self.read_quota()
                except (ServerError, OSError, ValueError, TypeError, KeyError):
                    self.publish(row, Observation("quota", "暂未读到官方额度，稍后重新确认", decision.turn_id),
                                 delay=30, cleared=cleared)
                    return
                account = quota.get("account")
                if not isinstance(account, str) or not account:
                    self.publish(row, Observation("quota", "官方额度暂未返回账户标识，稍后重新确认", decision.turn_id),
                                 delay=30, cleared=cleared)
                    return
                if account != row["account"]:
                    self.publish(row, Observation("attention", "官方额度对应账户与托管时的账户不一致"))
                    return
                if not permits_work(quota):
                    now = int(time.time())
                    self.publish(row, decision, delay=next_quota_delay(quota, now, 30),
                                 reset_at=quota_reset_at(quota, now), cleared=cleared)
                    return
                if decision.native_goal:
                    self.publish(row, Observation("goal_ready", "请在 Codex 桌面端恢复原生 Goal，守护会继续跟踪",
                                                  decision.turn_id), delay=30, cleared=cleared)
                    return
                self.resume(row, desktop, snapshot, decision)
        except (DesktopUnavailable, OSError) as error:
            detail = str(error) if isinstance(error, DesktopUnavailable) else "桌面连接暂不可用"
            self.publish(row, Observation("connecting", detail))
        except (DesktopError, ValueError, KeyError, TypeError, AttributeError):
            self.publish(row, Observation("attention", "无法安全核对桌面会话协议或状态，请在 Codex 查看"))

    def resume(self, row, desktop, snapshot, decision):
        thread_id = row["thread_id"]
        original_owner = desktop.owner
        fresh = desktop.snapshot(thread_id)
        confirmed = inspect(fresh, row["cwd"])
        if (desktop.owner != original_owner or confirmed.status != "quota"
                or fingerprint(snapshot, decision) != fingerprint(fresh, confirmed)):
            self.publish(row, Observation("connecting", "原会话状态已变化，重新检查"))
            return
        revision = desktop.revision
        desktop.drain()
        if revision != desktop.revision:
            self.publish(row, Observation("connecting", "桌面端收到新状态，重新检查"))
            return
        message_id = str(uuid.uuid4())
        attempted = False

        def record_and_send(packet):
            nonlocal attempted
            with self.send_lock:
                with self.store.connect(write=True) as con:
                    current = self.current(con, row)
                    if (current is None or not current["enabled"] or self.stopping.is_set()
                            or self.managed_job(con, thread_id)):
                        raise DesktopUnavailable("会话的守护授权或执行状态已变化")
                    pending = {"message_id": message_id, "previous_turn": decision.turn_id}
                    self.save(con, current, {"pending": pending, "status": "confirming", "reset_at": None,
                                            "detail": "已记录续跑请求，等待桌面端回执"}, next_check=time.time())
                attempted = True
                desktop.send(packet)

        try:
            turn_id = desktop.resume(thread_id, CONTINUE, message_id, record_and_send)
        except (DesktopError, OSError, ValueError, KeyError, TypeError, AttributeError):
            if not attempted:
                raise
            self.publish(row, Observation("attention", "续跑发送结果未确认，请在原会话核对"))
            return
        with self.store.connect(write=True) as con:
            current = self.current(con, row)
            if current is None:
                return
            data = json.loads(current["state"])
            changes = {"pending": None, "last_resumed": decision.turn_id, "resumes": data["resumes"] + 1,
                       "expected": {"id": turn_id, "deadline": time.time() + DELIVERY_TIMEOUT}}
            if current["enabled"]:
                changes.update(status="confirming", detail="原会话已接受续跑，正在核对新回合", turn_id=turn_id)
            self.save(con, current, changes, next_check=time.time() + 2 if current["enabled"] else None)
