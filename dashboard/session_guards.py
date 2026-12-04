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
from dashboard.desktop import (Desktop, DesktopError, DesktopRequestRejected, DesktopThreadNotOpen,
                               DesktopUnavailable, open_local_thread)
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
    interruptible: bool = False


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


def same_workspace(state, cwd):
    return (state.get("hostId") == "local" and state.get("ephemeral") is False and state.get("cwd")
            and Path(state["cwd"]).resolve() == Path(cwd).resolve())


def find_turn(state, turn_id):
    history = (state.get("turnHistory") or {}).get("history") or {}
    turns = (history.get("entitiesByKey") or {}).values() if history else (state.get("turns") or [])
    return next((turn for turn in turns if isinstance(turn, dict) and turn.get("turnId") == turn_id), None)


def stopped_turn(turn):
    if not turn:
        return None
    result = {"interrupted": ("interrupted", "已停止目标回合，可以继续原任务或发送新指令"),
              "completed": ("finished", "目标回合已完成"),
              "failed": ("finished", "目标回合已结束，Codex 报告执行失败")}.get(turn.get("status"))
    return Observation(*result, turn["turnId"]) if result else None


def inspect(state, cwd):
    if not same_workspace(state, cwd):
        return Observation("attention", "原会话的运行位置或类型无法确认")
    if state.get("resumeState") != "resumed":
        return Observation("connecting", "等待桌面端加载原会话")
    runtime = state.get("threadRuntimeStatus") or {}
    turn = latest_turn(state)
    turn_id = turn.get("turnId") if isinstance(turn, dict) else None
    goal = state.get("threadGoal")
    goal_status = goal.get("status") if isinstance(goal, dict) else None
    interruptible = (isinstance(turn_id, str) and bool(turn_id) and runtime.get("type") == "active"
                     and turn.get("status") == "inProgress" and (goal is None or goal_status == "complete"))
    if (not isinstance(state.get("requests"), list) or state["requests"] or state.get("threadGoalResumeConfirmation")
            or state.get("queuedFollowUps") or state.get("unconfirmedTurnSubmissions")):
        return Observation("attention", "原会话有待处理的审批、输入或消息，请在 Codex 核对", turn_id,
                           interruptible=interruptible and not state.get("queuedFollowUps")
                           and not state.get("unconfirmedTurnSubmissions"))
    if goal is not None:
        if goal_status == "complete" and runtime.get("type") != "active" and turn_id is None:
            return Observation("finished", "Codex 已标记原生 Goal 完成")
        if goal_status == "paused":
            return Observation("attention", "原生 Goal 已暂停，请在 Codex 核对")
        if goal_status in ("blocked", "budgetLimited"):
            return Observation("attention", "原生 Goal 遇到阻塞或达到任务预算，请在 Codex 核对")
        if goal_status not in ("active", "usageLimited", "complete"):
            return Observation("attention", "无法确认原生 Goal 的状态，请在 Codex 核对")
    if runtime.get("type") == "active":
        if runtime.get("activeFlags"):
            return Observation("attention", "原会话在等待审批或输入，请在 Codex 处理", turn_id,
                               interruptible=interruptible)
        return Observation("running", "原会话正在执行", turn_id, interruptible=interruptible)
    if runtime.get("type") not in ("idle", "systemError"):
        return Observation("connecting", "等待桌面端同步原会话状态", turn_id)
    if goal_status == "usageLimited":
        return Observation("quota", "原生 Goal 因 Codex 额度耗尽暂停", turn_id, native_goal=True)
    if not isinstance(turn_id, str) or not turn_id:
        return Observation("attention", "无法核对原会话最新回合的标识")
    status = turn.get("status")
    if status == "inProgress" or (status == "completed" and goal_status == "active"):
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
    def __init__(self, store, codex, *, desktop=Desktop, thread_reader=discover_threads, quota_reader=None,
                 thread_opener=open_local_thread):
        self.store = store
        self.codex = codex
        self.desktop = desktop
        self.thread_reader = thread_reader
        self.thread_opener = thread_opener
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
                          "resume_on_quota": data.get("resume_on_quota", True),
                          "interruptible": data.get("interruptible", False),
                          "next_check_at": utc_iso(row["next_check_at"]), "updated_at": utc_iso(row["updated_at"]),
                          "reset_at": utc_iso(data.get("reset_at"))}

    def list(self):
        with self.store.connect() as con:
            return [self.public(row) for row in con.execute("SELECT * FROM session_guards ORDER BY updated_at DESC")]

    def live_status(self, thread_id):
        target = next((row for row in self.candidates() if row["id"] == thread_id), None)
        if target is None:
            raise PlanError("所选会话在当前 Codex 账户中不可用", 404)
        try:
            with self.desktop() as desktop:
                snapshot = desktop.snapshot(thread_id)
            observation = inspect(snapshot, target["cwd"])
            runtime = (snapshot.get("threadRuntimeStatus") or {}).get("type")
            running = bool(same_workspace(snapshot, target["cwd"])) and runtime == "active"
        except DesktopThreadNotOpen:
            observation = Observation("connecting", "派发前会尝试加载这个会话，并复核是否可发送")
            running = False
        except (DesktopError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise PlanError("暂时无法核对 Codex 会话状态，请稍后重试", 503) from error
        return {"running": running or observation.status == "running", "turn_id": observation.turn_id,
                "interruptible": observation.interruptible, "detail": observation.detail}

    def enroll(self, thread_id, resume_on_quota=True):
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
            previous = json.loads(row["state"]) if row is not None else {}
            if previous.get("pending"):
                raise PlanError("上一次续跑结果未确认，请先在原会话核对", 409)
            if row is not None and row["enabled"]:
                if previous.get("resume_on_quota", True) != resume_on_quota:
                    self.save(con, row, {"resume_on_quota": resume_on_quota}, next_check=now)
                    row = self.current(con, row)
                    self.wake.set()
                return self.public(row)
            if self.managed_job(con, thread_id):
                raise PlanError("该会话已有平台任务负责执行，请先停止该任务的监测", 409)
            state = previous | {"status": "connecting", "detail": "等待核对桌面实时会话", "reset_at": None,
                                "expected": None, "interruptible": False, "resume_on_quota": resume_on_quota,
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
            data = json.loads(row["state"])
            if data.get("expected_interrupt") or (data.get("expected") or {}).get("action") == "start":
                raise PlanError("正在确认控制指令，请稍候", 409)
            self.save(con, row, {"status": "stopped", "detail": "已停止观察，可在控制台继续控制原会话",
                                 "reset_at": None}, enabled=False)
            saved = self.current(con, row)
        self.wake.set()
        return self.public(saved)

    def control(self, thread_id, *, prompt=None, turn_id=None, resume_on_quota=None):
        with self.store.connect() as con:
            row = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
        if row is None:
            raise PlanError("请先将目标会话加入控制台", 404)
        self.check_control_available(row, prompt)
        if prompt is not None:
            try:
                quota = self.read_quota()
                account = quota.get("account")
                allowed = permits_work(quota)
            except (OSError, ServerError, ValueError, KeyError, TypeError, AttributeError) as error:
                raise PlanError("暂时无法核对 Codex 账户和可用额度，请稍后再发起", 503) from error
            if account != row["account"]:
                raise PlanError("当前 Codex 账户与加入控制台时的账户不一致", 409)
            if not allowed:
                raise PlanError("官方额度暂未允许新回合，请在额度恢复后发起", 409)
        try:
            return self.send_control(row, prompt, turn_id, resume_on_quota)
        except PlanError:
            raise
        except DesktopUnavailable as error:
            raise PlanError(str(error), 503) from error
        except (DesktopError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise PlanError("无法核对原会话的实时连接或状态", 503) from error

    @staticmethod
    def check_control_available(row, prompt):
        state = json.loads(row["state"])
        if state.get("pending") or state.get("expected_interrupt") or (prompt is not None and state.get("expected")):
            raise PlanError("上一条指令仍在确认，请先查看会话状态", 409)

    def send_control(self, row, prompt, turn_id, resume_on_quota):
        thread_id = row["thread_id"]
        if prompt is not None:
            # Preflight the owner. A history-only conversation has no desktop listener yet.
            try:
                with self.desktop() as desktop:
                    return self.send_to_owner(row, desktop, prompt, turn_id, resume_on_quota)
            except DesktopThreadNotOpen:
                self.thread_opener(thread_id)
                for _ in range(3):
                    time.sleep(0.4)
                    try:
                        with self.desktop() as desktop:
                            return self.send_to_owner(row, desktop, prompt, turn_id, resume_on_quota)
                    except DesktopThreadNotOpen:
                        continue
                raise DesktopUnavailable("桌面端尚未加载该会话，请稍后重试")
        with self.desktop() as desktop:
            return self.send_to_owner(row, desktop, prompt, turn_id, resume_on_quota)

    def send_to_owner(self, row, desktop, prompt, turn_id, resume_on_quota):
        thread_id = row["thread_id"]
        snapshot = desktop.snapshot(thread_id)
        observation = inspect(snapshot, row["cwd"])
        if not same_workspace(snapshot, row["cwd"]):
            raise PlanError("原会话的工作目录或运行环境已变化，请刷新后再试", 409)
        if snapshot.get("resumeState") != "resumed":
            raise DesktopThreadNotOpen("Codex 桌面端尚未加载该会话")
        goal = snapshot.get("threadGoal")
        if goal is not None and (not isinstance(goal, dict) or goal.get("status") != "complete"):
            raise PlanError("该会话使用原生 Goal，请在 Codex 桌面端控制 Goal", 409)
        turn = latest_turn(snapshot) or {}
        message_id = str(uuid.uuid4())
        action = "interrupt" if prompt is None else "start"
        pending = {"message_id": message_id, "previous_turn": turn.get("turnId"), "action": action}
        if prompt is None:
            if not observation.interruptible or observation.turn_id != turn_id:
                raise PlanError("当前活动回合已变化，请刷新状态后再停止", 409)
        elif (observation.status in ("running", "connecting")
                or (snapshot.get("threadRuntimeStatus") or {}).get("type") not in ("idle", "systemError")
                or not isinstance(snapshot.get("requests"), list) or snapshot["requests"]
                or snapshot.get("queuedFollowUps") or snapshot.get("unconfirmedTurnSubmissions")
                or snapshot.get("threadGoalResumeConfirmation")):
            raise PlanError("原会话仍在运行或存在待处理操作，请等待或停止当前回合", 409)
        elif turn_id is not None and (turn.get("turnId") != turn_id or turn.get("status") != "interrupted"):
            raise PlanError("原会话已出现其他回合，请刷新并查看当前进度", 409)
        revision = desktop.revision
        tracked = None

        def record_and_send(packet):
            nonlocal tracked
            desktop.drain()
            if desktop.revision != revision:
                raise PlanError("原会话状态刚刚变化，请刷新后重试", 409)
            with self.store.connect(write=True) as con:
                current = self.current(con, row)
                if current is None or self.stopping.is_set() or self.managed_job(con, thread_id):
                    raise PlanError("会话控制权已变化，请刷新任务状态", 409)
                self.check_control_available(current, prompt)
                con.execute("UPDATE session_guards SET generation=generation+1 WHERE thread_id=?", (thread_id,))
                changes = {"pending": pending, "expected": None, "status": "confirming",
                           "detail": "正在等待 Codex 桌面端回执", "interruptible": False, "reset_at": None}
                if resume_on_quota is not None:
                    changes["resume_on_quota"] = resume_on_quota
                self.save(con, current, changes, enabled=True, next_check=time.time() + DELIVERY_TIMEOUT)
                tracked = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
            desktop.send(packet)

        with self.send_lock:
            try:
                if prompt is None:
                    desktop.interrupt(thread_id, turn_id, record_and_send)
                else:
                    turn_id = desktop.resume(thread_id, prompt, message_id, record_and_send)
            except DesktopRequestRejected as error:
                if tracked is None:
                    raise
                with self.store.connect(write=True) as con:
                    self.save(con, tracked, {"pending": None, "status": observation.status,
                                             "detail": observation.detail, "turn_id": observation.turn_id,
                                             "interruptible": observation.interruptible}, enabled=False)
                raise PlanError(str(error), 409) from error
            except (DesktopError, OSError, ValueError, KeyError, TypeError, AttributeError):
                if tracked is None:
                    raise
                changes = {"status": "attention", "detail": "指令结果未确认，请重新核对原会话"}
                enabled = False
            else:
                expectation = {"id": turn_id, "deadline": time.time() + DELIVERY_TIMEOUT, "action": action,
                               "request": pending}
                changes = {"pending": None, "turn_id": turn_id,
                           "detail": "Codex 已接收启动指令，正在核对新回合" if prompt is not None
                           else "Codex 已接收停止指令，正在核对回合状态"}
                changes["expected" if prompt is not None else "expected_interrupt"] = expectation
                if prompt is None:
                    changes["last_resumed"] = turn_id
                enabled = True
            with self.store.connect(write=True) as con:
                self.save(con, tracked, changes, enabled=enabled, next_check=time.time() + 1 if enabled else None)
                result = self.public(self.current(con, tracked))
        self.wake.set()
        return result

    def reconcile(self, thread_id):
        with self.store.connect() as con:
            row = con.execute("SELECT * FROM session_guards WHERE thread_id=?", (thread_id,)).fetchone()
        pending = json.loads(row["state"]).get("pending") if row else None
        if not pending or row["enabled"]:
            raise PlanError("该会话当前没有需要核对的发送", 409)
        try:
            with self.desktop() as desktop:
                snapshot = desktop.snapshot(thread_id)
        except (DesktopError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise PlanError("暂时无法读取原会话。请保持 Codex 桌面端运行，或打开原会话后再核对", 503) from error
        if not same_workspace(snapshot, row["cwd"]) or snapshot.get("resumeState") != "resumed":
            raise PlanError("还无法核对原会话，请等待桌面端完成加载", 409)
        turn = latest_turn(snapshot) or {}
        turn_id = turn.get("turnId")
        previous = pending["previous_turn"]
        observation = inspect(snapshot, row["cwd"])
        if pending.get("action") == "interrupt":
            if turn_id == previous and observation.interruptible:
                observation = Observation("running", "目标回合仍在运行。可以重试停止当前回合", turn_id,
                                          interruptible=True)
            elif turn_id == previous and (ended := stopped_turn(turn)):
                observation = ended
            elif turn_id == previous and turn.get("status") == "inProgress" and observation.status != "connecting":
                observation = Observation(observation.status, "目标回合仍未结束。" + observation.detail, turn_id)
            elif turn_id and turn_id != previous and observation.status != "connecting":
                observation = Observation(observation.status, "原会话已切换回合。" + observation.detail,
                                          turn_id, interruptible=observation.interruptible)
            else:
                raise PlanError("桌面端状态仍在同步，请稍后核对当前回合", 409)
        else:
            if not turn_id or (turn_id != pending["accepted_turn"] if pending.get("accepted_turn") else turn_id == previous):
                raise PlanError("原会话尚未显示新回合，请先等待或检查 Codex 中的发送结果", 409)
            if pending.get("action") != "start":
                observation = Observation("stopped", "已核对原会话，可重新观察或发送新任务", turn_id)
        with self.send_lock, self.store.connect(write=True) as con:
            saved = self.current(con, row)
            if saved is None or saved["enabled"] or json.loads(saved["state"]).get("pending") != pending:
                raise PlanError("守护状态已变化，请刷新后重试", 409)
            changes = {"pending": None, "last_resumed": previous, "turn_id": observation.turn_id,
                       "status": observation.status, "detail": observation.detail,
                       "interruptible": observation.interruptible}
            self.save(con, saved, changes)
            return self.public(self.current(con, saved))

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
                      "reset_at": reset_at, "interruptible": observation.interruptible}
            if cleared:
                update["expected"] = None
            self.save(con, current, update, enabled=enabled, next_check=time.time() + delay if enabled else None)

    def finish_confirmation(self, row, changes):
        with self.store.connect(write=True) as con:
            current = self.current(con, row)
            if current is not None and current["enabled"]:
                changes = {"expected_interrupt": None, "expected": None, "interruptible": False} | changes
                self.save(con, current, changes, enabled=False)

    def check(self, row):
        thread_id = row["thread_id"]
        state = json.loads(row["state"])
        if state.get("pending"):
            self.publish(row, Observation("attention", "上次指令结果未确认，请重新核对原会话"))
            return
        stopping = state.get("expected_interrupt")
        expected_start = state.get("expected")
        expected = stopping or expected_start
        if expected and time.time() >= expected["deadline"]:
            pending = expected.get("request")
            if pending and not stopping:
                pending = pending | {"accepted_turn": expected["id"]}
            self.finish_confirmation(row, {"status": "attention", "detail": "确认超时，请重新核对原会话",
                                           "pending": pending})
            return
        try:
            with self.desktop() as desktop:
                snapshot = desktop.snapshot(thread_id)
                decision = inspect(snapshot, row["cwd"])
                if stopping:
                    if same_workspace(snapshot, row["cwd"]) and snapshot.get("resumeState") == "resumed":
                        ended = stopped_turn(find_turn(snapshot, stopping["id"]))
                        if ended:
                            result = ended if decision.turn_id in (None, ended.turn_id) else decision
                            self.finish_confirmation(row, {"status": result.status, "detail": result.detail,
                                                           "turn_id": result.turn_id,
                                                           "interruptible": result.interruptible})
                            return
                    self.publish(row, Observation("confirming", "正在核对目标回合是否结束", stopping["id"]), delay=2)
                    return
                expected_id = (expected_start or {}).get("id")
                if expected_id and expected_id != decision.turn_id and (
                        expected_start.get("action") == "start" or decision.status != "attention"):
                    self.publish(row, Observation("confirming", "已收到启动回执，等待原会话显示对应回合", expected_id), delay=2)
                    return
                cleared = expected_id is not None and expected_id == decision.turn_id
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
                if not state.get("resume_on_quota", True):
                    self.publish(row, Observation("attention", "额度已恢复，可发送指令继续原会话", decision.turn_id),
                                 cleared=cleared)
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
            if expected and expected.get("request"):
                self.publish(row, Observation("confirming", "暂时无法核对指令结果，稍后重试", expected["id"]), delay=2)
            else:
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
                            or not json.loads(current["state"]).get("resume_on_quota", True)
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
