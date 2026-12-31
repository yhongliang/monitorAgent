#!/usr/bin/env python3
"""Monitor one local Codex thread and continue it after verified quota recovery."""

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import relay
import relay_memory
import tempfile
import json
from pathlib import Path
import os
import sys
from threading import Event
import time
from typing import Callable

from app_server import AppServer, ConnectionError, RpcError, ServerError
from reviewer import review, validate_review


CONTINUE = (
    "请从当前会话的进度继续原任务。先检查工作区和已经完成的步骤，"
    "按原范围完成剩余任务并验证。遇到需要用户决定的事项时停止并报告。"
)
ROUTING_TYPES = {"off": "关闭", "development": "开发", "docs": "文档", "tests": "测试", "review": "审核"}
# Keep legacy card fields readable when loading existing local configurations.
DEFAULTS = {
    "routing_type": "off",
    "cwd": ".", "prompt": None, "thread_id": None, "codex_project_id": None, "continuation": CONTINUE,
    "socket": None, "allow_detached_resume": False, "poll_seconds": 30,
    "max_resumes": 4, "resume_until_complete": False, "max_auto_resets": 0, "reserve_reset_cards": 1,
    **dict.fromkeys(relay.BUDGET_LIMITS, 0),
    "antigravity": False, "skip_card_within_seconds": 900, "reviewer": None,
}
RUN_OPTIONS = {"approvalPolicy": "never", "sandbox": "workspace-write"}
MONITOR_PAUSED = 75


class RunControl:
    """Communicate with a supervising service without changing the CLI workflow."""

    def __init__(self, observe: Callable[[str, str, dict], None], should_stop=None, before_dispatch=None,
                 retry_interrupted_turn=None):
        self.observe = observe
        self.stop = Event()
        self.should_stop = should_stop
        self.before_dispatch = before_dispatch
        self.retry_interrupted_turn = retry_interrupted_turn

    def is_stopping(self):
        return self.stop.is_set() or (self.should_stop is not None and self.should_stop())


def log(message):
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}", flush=True)


def load_job(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.keys() - DEFAULTS.keys():
        raise ValueError("任务配置必须是对象，并且只能使用示例中列出的字段")
    job = DEFAULTS | raw
    for key in ("cwd", "prompt", "thread_id", "codex_project_id", "continuation", "socket"):
        value = job[key]
        if value is None and key in ("prompt", "thread_id", "codex_project_id", "socket"):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必须是非空字符串")
    if bool(job["prompt"]) == bool(job["thread_id"]):
        raise ValueError("prompt 与 thread_id 必须且只能配置一个")
    for key, maximum in relay.BUDGET_LIMITS.items():
        if type(job[key]) is not int or not 0 <= job[key] <= maximum:
            raise ValueError(f"{key} 必须为 0 至 {maximum} 的整数")
    if type(job["antigravity"]) is not bool:
        raise ValueError("antigravity 必须是布尔值")
    routing = job["routing_type"]
    if not isinstance(routing, str) or routing not in ROUTING_TYPES:
        raise ValueError("routing_type 仅支持 off、development、docs、tests、review")
    if routing != "off" and not job["antigravity"]:
        raise ValueError("按任务类型分配需要先启用接力")
    if job["antigravity"] and (job["thread_id"] or job["socket"] or len(job["prompt"]) > 12000):
        raise ValueError("接力仅支持独立新任务，指令最多 12000 字")
    if job["thread_id"] and job["codex_project_id"]:
        raise ValueError("codex_project_id 只适用于新建会话")
    if type(job["allow_detached_resume"]) is not bool:
        raise ValueError("allow_detached_resume 必须是布尔值")
    if type(job["resume_until_complete"]) is not bool:
        raise ValueError("resume_until_complete 必须是布尔值")
    if job["thread_id"] and not (job["socket"] or job["allow_detached_resume"]):
        raise ValueError("接管现有线程需要 socket，已关闭的线程可显式使用 allow_detached_resume")
    for key in ("poll_seconds", "max_resumes", "max_auto_resets",
                "reserve_reset_cards", "skip_card_within_seconds"):
        minimum = 5 if key == "poll_seconds" else 0
        if type(job[key]) is not int or job[key] < minimum:
            raise ValueError(f"{key} 必须是大于等于 {minimum} 的整数")
    if job["poll_seconds"] > 300:
        raise ValueError("poll_seconds 最大为 300")
    job["cwd"] = str((path.parent / Path(job["cwd"]).expanduser()).resolve(strict=True))
    if not Path(job["cwd"]).is_dir():
        raise ValueError("cwd 必须是目录")
    if job["socket"]:
        job["socket"] = str((path.parent / Path(job["socket"]).expanduser()).resolve())
    if job["reviewer"] is not None:
        validate_review(job["reviewer"])
    return job


@contextmanager
def lock_job(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if not handle.tell():
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as error:
            raise ValueError("此任务已有一个监测进程") from error
        yield


class State:
    def __init__(self, path, job):
        self.path = path
        identity = {k: job[k] for k in ("cwd", "prompt", "thread_id", "socket")}
        if job.get("codex_project_id"):
            identity["codex_project_id"] = job["codex_project_id"]
        if job.get("antigravity"):
            identity["antigravity"] = True
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self.data = {"fingerprint": fingerprint, "thread_id": job["thread_id"], "resumes": 0}
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
            if self.data["fingerprint"] != fingerprint:
                raise ValueError("此配置已绑定其他任务。请人工复核并用新的配置文件名开始")
            if job.get("antigravity"):
                relay_memory.validate(job, self.data)

    def save(self, **changes):
        self.data.update(changes)
        write_checkpoint(self.path, self.data)


def write_checkpoint(path, data):
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp, path)
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def limits(server):
    try:
        response = server.call("account/rateLimits/read")
    except RpcError as error:
        if error.code in (-32001, -32603):
            raise ConnectionError("暂时无法读取官方额度") from error
        raise
    main = (response.get("rateLimitsByLimitId") or {}).get("codex") or response["rateLimits"]
    if main.get("limitId") not in (None, "codex"):
        raise ValueError("App Server 没有返回 Codex 主额度")
    windows = {w.get("windowDurationMins"): w
               for w in (main.get("primary"), main.get("secondary")) if w}
    return {
        "short": windows.get(300), "weekly": windows.get(10080),
        "allowed": response.get("ordinaryUsageAllowed"), "account": response.get("accountId"),
        "blocked_type": main.get("rateLimitReachedType"),
        "cards": response.get("rateLimitResetCredits") or {},
    }


def quota_summary(quota):
    summary = {k: quota[k] for k in ("short", "weekly", "allowed", "blocked_type")} | {
        "available_reset_cards": quota["cards"].get("availableCount"),
    }
    for key in ("short", "weekly"):
        window = summary[key]
        if window and type(window.get("resetsAt")) is int:
            reset_time = datetime.fromtimestamp(window["resetsAt"]).astimezone()
            summary[key] = window | {"resetsAtLocal": reset_time.isoformat(timespec="seconds")}
    return summary


def permits_work(quota):
    return quota["allowed"] is True and all(
        quota[k] and type(quota[k].get("usedPercent")) in (int, float) and 0 <= quota[k]["usedPercent"] < 100 for k in ("short", "weekly")
    )


def route_agent(job, quota, *, initial=True, eligible=True, verifying=False):
    """Select a candidate before local CLI, budget and workspace checks."""
    kind = job.get("routing_type", "off")
    can_relay = job.get("antigravity") and eligible and kind != "review"
    used = [(quota[key] or {}).get("usedPercent") for key in ("short", "weekly")]
    if kind != "off" and not all(type(value) in (int, float) and 0 <= value <= 100 for value in used):
        return "wait", "额度窗口缺失或无效"
    if relay.exhausted(quota):
        if kind == "review":
            return "wait", "审核仅由 Codex 执行，等待额度恢复"
        if can_relay:
            return "agy", "Codex 额度已耗尽"
        return "wait", "Codex 额度已耗尽，本轮不再接力"
    if not permits_work(quota):
        return "wait", "服务尚未确认可用额度"
    if verifying:
        return "wait", "等待中断后的额度复查"
    if kind in ("docs", "tests") and initial and can_relay and max(used) >= 90:
        window = "5 小时" if used[0] >= used[1] else "周"
        return "agy", f"首次派发，{window}额度已用 {max(used):g}%，达到 90% 分流阈值"
    if kind == "review":
        return "codex", "额度可用，审核仅由 Codex 执行"
    if not eligible:
        return "codex", "额度可用，本轮不再接力"
    return "codex", "两个额度窗口均可用，未触发分流"


def bind_account(state, quota):
    account = quota["account"]
    previous = state.data.get("account")
    if previous and account != previous:
        raise ValueError("官方额度响应的账户与任务绑定账户不一致")
    if account and not previous:
        state.save(account=account)


def quota_reset_at(quota, now):
    resets = [
        window["resetsAt"] for window in (quota["short"], quota["weekly"])
        if window and type(window.get("usedPercent")) in (int, float) and window["usedPercent"] >= 100
        and type(window.get("resetsAt")) is int and window["resetsAt"] > now
    ]
    return max(resets, default=None)


def next_quota_delay(quota, now, poll, attempts=0):
    reset = quota_reset_at(quota, now)
    # The slower exhausted window controls recovery. Recheck at least every 15 minutes
    # because the account can also be reset manually.
    if reset is not None:
        return min(900, max(5, reset - now + 2))
    return min(300, poll * 2 ** min(attempts, 6))


def read_thread(server, thread_id):
    params = {"threadId": thread_id}
    thread = server.call("thread/read", params)["thread"]
    if thread["status"]["type"] == "active":
        return thread, {"status": "inProgress"}
    try:
        turns = server.call("thread/turns/list", params | {
            "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
        })["data"]
        return thread, turns[0] if turns else {}
    except RpcError as error:
        if error.code != -32601 and "list_turns is not supported" not in str(error):
            raise
        thread = server.call("thread/read", params | {"includeTurns": True})["thread"]
        turns = thread.get("turns") or []
        return thread, turns[-1] if turns else {}


def ensure_thread(thread, cwd):
    if thread["modelProvider"] != "openai":
        raise ValueError("此任务需要使用 OpenAI 官方提供方的 Codex 线程")
    if not thread.get("cwd") or Path(thread["cwd"]).resolve() != Path(cwd):
        raise ValueError("线程工作目录与配置的 cwd 不一致")


def usage_interrupted(turn):
    return (turn.get("status") == "failed"
            and (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded")


def matches_review(data, turn):
    """Accept only the dispatched review or its still-visible predecessor."""
    expected = data.get("expected_turn")
    # Older checkpoints may still carry the acknowledged ID in expected_turn.
    review_turn = data.get("review_turn") or expected
    if expected and (not turn or turn.get("id") == data.get("previous_turn")):
        return True  # The existing expected_deadline logic handles propagation delay.
    if review_turn:
        return turn.get("id") == review_turn
    # Waiting for quota after agy returned, before Codex has started reviewing.
    return usage_interrupted(turn) and turn.get("id") == data.get("relay_marker")


def goal_status(server, thread_id):
    goal = server.call("thread/goal/get", {"threadId": thread_id}).get("goal")
    return goal["status"] if goal else None


def budget_expired(job, state, control, now=None):
    if not job.get("task_minutes"):
        return False
    if relay.remaining(job, state, int(time.time()) if now is None else now) != 0:
        return False
    report(control, "manual_check", "任务总时限已到，停止新派发，请核对工作区")
    return True


def dispatch_turn(server, job, state, thread_id, previous_turn, goal, fresh=False, control=None,
                  retry_interrupted=False):
    initial = not previous_turn and goal != "usageLimited"
    if not fresh:
        options = {"threadId": thread_id, "cwd": job["cwd"]}
        thread = server.call("thread/resume", options | RUN_OPTIONS | {"excludeTurns": True})["thread"]
        ensure_thread(thread, job["cwd"])
        current, latest = read_thread(server, thread_id)
        status = current["status"]["type"]
        quota_error = status == "systemError" and (goal == "usageLimited" or usage_interrupted(latest))
        if ((status != "idle" and not quota_error) or latest.get("id") != previous_turn
                or goal_status(server, thread_id) != goal
                or (retry_interrupted and latest.get("status") != "interrupted")):
            raise ConnectionError("线程状态已变化，将重新读取")
    if control and control.is_stopping():
        return False
    if budget_expired(job, state, control):
        return False
    resumes = state.data["resumes"] + (not initial)
    state.save(thread_id=thread_id, dispatch={"previous_turn": previous_turn}, resumes=resumes)
    if goal == "usageLimited":
        server.call("thread/goal/set", {"threadId": thread_id, "status": "active"})
        state.save(dispatch=None)
        report(control, "running", "已恢复额度受限的 Codex Goal", thread_id=thread_id, resumes=resumes, goal_resume=True)
        return True
    turn = server.call("turn/start", {
        "threadId": thread_id,
        "approvalPolicy": "never",
        "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False},
        "input": [{"type": "text", "text": relay.instructions(job, state, initial)}],
    })["turn"]
    # Keep the review identity even after expected_turn is cleared on first observation.
    review = {"review_turn": turn["id"]} if state.data.get("review_pending") else {}
    state.save(dispatch=None, expected_turn=turn["id"], previous_turn=previous_turn,
               expected_deadline=time.time() + 120, **review)
    if state.data.get("review_pending"):
        report(control, "relay_review", "Codex 正在审核交接内容并继续任务", review="started")
    report(control, "running", "Codex 回合已启动" if initial else "Codex 已沿原线程续跑",
           thread_id=thread_id, turn_id=turn["id"], resumes=resumes)
    return True


def report(control, event, message, **details):
    if event == "running" and details.get("turn_id"):
        log(f"{message} · 回合 {details['turn_id']}，线程 {details['thread_id']}")
    else:
        log(message)
    if control:
        control.observe(event, message, details)


def announce(job, event, message, quota=None, turn=None, control=None, **details):
    if quota is not None:
        details["quota"] = quota_summary(quota)
    report(control, event, message, **details)
    if job["reviewer"]:
        context = {"status": event, "turn_status": (turn or {}).get("status")}
        if quota is not None:
            context["quota"] = quota_summary(quota)
        report(control, "review", f"第三方模型 · {review(job['reviewer'], context)}")


def supervise(server, job, state, control=None, *, on_progress=None):
    thread_id = state.data["thread_id"]
    if control:
        control.observe("synced", "已读取执行状态", {"thread_id": thread_id,
                        "resumes": state.data["resumes"],
                        "reset_count": state.data.get("reset_successes", 0)})
    if state.data.get("relay_active", False) is not False:
        raise ValueError("Antigravity 派发结果未确认，请先检查工作区，见 docs/relay.md")
    if state.data.get("dispatch") is not None:
        raise ValueError("上次派发结果未确认，请先检查会话，避免重复发出指令")
    if job.get("antigravity") and job.get("task_minutes"):
        relay.remaining(job, state, int(time.time()))
    wait_attempts = 0
    account = server.call("account/read", {"refreshToken": False})
    if (account.get("account") or {}).get("type") != "chatgpt":
        raise ValueError("请用 ChatGPT 账户登录 Codex CLI，确认当前 App Server 的登录方式")
    last_notice = None
    last_route = None
    while True:
        turn = {}
        goal = None
        status = None
        if control and control.is_stopping() and not thread_id:
            return MONITOR_PAUSED
        if thread_id:
            expected = state.data.get("expected_turn")
            try:
                thread, turn = read_thread(server, thread_id)
            except RpcError as error:
                message = str(error)
                rollout_pending = message.startswith("thread/read:") and (
                    "no rollout found" in message or ("rollout at " in message and " is empty" in message)
                )
                if not (expected and rollout_pending and time.time() < state.data["expected_deadline"]):
                    raise
                # Acknowledgement can arrive before the first session entry is persisted.
                time.sleep(2)
                continue
            ensure_thread(thread, job["cwd"])
            status = thread["status"]["type"]
            if status == "active":
                if on_progress:
                    on_progress()
                flags = thread["status"].get("activeFlags") or []
                notice = "等待用户审批或输入" if flags else "Codex 正在运行"
                if last_notice != notice:
                    report(control, "approval" if flags else "running", notice, thread_id=thread_id)
                    last_notice = notice
                time.sleep(job["poll_seconds"])
                continue
            if state.data.get("review_pending"):
                if not matches_review(state.data, turn):
                    report(control, "manual_check", "最新回合与交接审核记录不一致，请核对原会话")
                    return 2
                if expected and not state.data.get("review_turn"):
                    state.save(review_turn=expected)
            if expected:
                deadline = state.data["expected_deadline"]
                turn_status = turn.get("status")
                if (
                    turn_status == "inProgress"
                    or (turn.get("id") == expected and turn_status == "interrupted"
                        and server.last_completed_turn_id != expected)
                ) and time.time() < deadline:
                    time.sleep(2)
                    continue
                legacy_newer_turn = (not job.get("resume_until_complete") and not state.data.get("review_pending")
                                     and turn and turn["id"] != state.data.get("previous_turn"))
                if turn.get("id") == expected or legacy_newer_turn:
                    state.save(expected_turn=None)
                elif time.time() < deadline:
                    time.sleep(job["poll_seconds"])
                    continue
                else:
                    raise ValueError("无法确认上一回合的结果，请检查会话")
            goal = goal_status(server, thread_id)

        usage_limited = goal == "usageLimited" or (goal is None and usage_interrupted(turn))
        if (status not in (None, "idle", "notLoaded") and not (status == "systemError" and usage_limited)
                or turn.get("status") == "inProgress"):
            raise ValueError("线程的运行状态需要人工检查")
        stopping = control and control.is_stopping()
        if stopping and not (goal == "complete" or (turn.get("status") == "completed" and not goal)):
            return MONITOR_PAUSED
        if state.data.get("pending_reset"):
            announce(job, "manual_check", "旧版重置卡请求待核对，请查看账户用量记录。自动兑换已关闭",
                     turn=turn, control=control)
            return 2
        if goal in ("paused", "blocked", "budgetLimited"):
            announce(job, goal, f"Codex Goal 状态为 {goal}，监测已停止", turn=turn, control=control)
            return 2
        if goal == "complete" or (turn.get("status") == "completed" and not goal):
            if job.get("antigravity"):
                relay.baseline(job, state)
            if state.data.get("review_pending"):
                if (goal or not state.data.get("review_turn")
                        or turn.get("id") != state.data["review_turn"]
                        or not relay.verified(server, thread_id, turn["id"])):
                    report(control, "manual_check", "Codex 尚未确认验收通过，请查看原会话", review="unconfirmed")
                    return 2
            announce(job, "completed", "Codex 回合已完成，请在会话中查看结果", turn=turn, control=control,
                     review="passed" if state.data.get("review_pending") else None)
            if state.data.get("review_pending"):
                changes = {}
                if "memory" in state.data:
                    memory = state.data["memory"]
                    changes["memory"] = memory | {"verified_turn": turn["id"],
                                                 "accepted": list(memory["source"]["requirements"])}
                state.save(finished=True, review_pending=False, **changes)
            else:
                state.save(finished=True)
            return 0
        if goal == "active" and not usage_limited:
            if on_progress:
                on_progress()
            # Give the native Goals dispatcher the opportunity to start subsequent turns.
            if last_notice != "goal":
                report(control, "running", "Codex Goal 仍处于活动状态")
                last_notice = "goal"
            time.sleep(job["poll_seconds"])
            continue
        retry_interrupted = bool(control and control.retry_interrupted_turn and goal is None
                                 and turn.get("status") == "interrupted"
                                 and turn.get("id") == control.retry_interrupted_turn)
        if not (usage_limited or retry_interrupted) and (turn or not job["prompt"]):
            message = ("最近的回合已中断，Codex 未报告额度耗尽。请在原会话核对"
                       if turn.get("status") == "interrupted" else "任务需要人工检查，监测已停止")
            announce(job, "manual_check", message, turn=turn, control=control)
            return 2
        if ((usage_limited or retry_interrupted) and not job.get("resume_until_complete")
                and state.data["resumes"] >= job["max_resumes"]):
            announce(job, "resume_limit", "已达到本任务的自动续跑次数上限", turn=turn, control=control)
            return 2

        if budget_expired(job, state, control):
            return 2
        quota = limits(server)
        bind_account(state, quota)
        now = int(time.time())
        if control and control.is_stopping():
            return MONITOR_PAUSED
        if budget_expired(job, state, control, now):
            return 2
        marker = turn.get("id") or ("goal" if usage_limited else None)
        if marker and state.data.get("limit_marker") != marker:
            state.save(limit_marker=marker, retry_after=now + 90)
        remaining_delay = state.data.get("retry_after", 0) - now if usage_limited else 0
        relay_marker = marker or "initial"
        eligible = not goal and not retry_interrupted and state.data.get("relay_marker") != relay_marker
        agent, reason = route_agent(job, quota, initial=not thread_id, eligible=eligible,
                                    verifying=remaining_delay > 0)
        kind = job.get("routing_type", "off")
        if kind != "off" and last_route != (relay_marker, agent, reason):
            label = {"wait": "等待", "agy": "拟交给 Antigravity", "codex": "选择 Codex"}[agent]
            report(control, "agent_route", f"{ROUTING_TYPES[kind]}任务 · {label}，{reason}",
                   agent=agent, routing_type=kind, reason=reason,
                   windows={k: (quota[k] or {}).get("usedPercent") for k in ("short", "weekly")})
            last_route = (relay_marker, agent, reason)
        if agent == "agy":
            relay.handoff(job, state, relay_marker, control, report)
            continue
        if agent == "wait":
            notice = "verifying_quota" if permits_work(quota) else "waiting_for_quota"
            delay = next_quota_delay(quota, now, job["poll_seconds"], wait_attempts)
            if job.get("antigravity") and not permits_work(quota) and quota_reset_at(quota, now) is None:
                wait_attempts += 1
            else:
                wait_attempts = 0
            left = relay.remaining(job, state, now)
            if left is not None:
                delay = min(delay, left)
            if permits_work(quota):
                delay = min(delay, max(5, remaining_delay))
            if last_notice != notice:
                announce(job, notice, f"等候额度确认 {json.dumps(quota_summary(quota), ensure_ascii=False)}",
                         quota=quota, turn=turn, control=control, next_check_at=now + delay,
                         reset_at=quota_reset_at(quota, now))
                last_notice = notice
            elif control:
                control.observe("quota_check", "额度已复查", {"quota": quota_summary(quota),
                                                           "next_check_at": now + delay})
            if on_progress:
                on_progress()
            if control:
                control.stop.wait(delay)
            else:
                time.sleep(delay)
            continue

        if job.get("antigravity"):
            relay.baseline(job, state)
        wait_attempts = 0
        fresh = not thread_id
        if fresh:
            if control and control.before_dispatch:
                control.before_dispatch()
            if control and control.is_stopping():
                return MONITOR_PAUSED
            if budget_expired(job, state, control):
                return 2
            options = RUN_OPTIONS | {"cwd": job["cwd"]}
            if job.get("codex_project_id"):
                options["projectId"] = job["codex_project_id"]
            thread = server.call("thread/start", options)["thread"]
            ensure_thread(thread, job["cwd"])
            if options.get("projectId") and thread.get("projectId") != options["projectId"]:
                raise ValueError("Codex 未确认新会话归属于选定项目")
            thread_id = thread["id"]
        if control and control.is_stopping():
            return MONITOR_PAUSED
        if not dispatch_turn(server, job, state, thread_id, turn.get("id"), goal, fresh=fresh, control=control,
                             retry_interrupted=retry_interrupted):
            if job.get("task_minutes") and relay.remaining(job, state, int(time.time())) == 0:
                return 2
            return MONITOR_PAUSED
        if on_progress:
            on_progress()
        last_notice = None


def workspace_lock(job):
    lock_id = hashlib.sha256(os.path.normcase(job["cwd"]).encode()).hexdigest()
    return lock_job(Path(tempfile.gettempdir()) / "monitorAgent-locks" / (lock_id + ".lock"))


def recover_relay(path):
    job = load_job(path)
    state_path = path.parent / ".monitor-state" / f"{path.name}.json"
    with lock_job(state_path.with_suffix(".lock")), workspace_lock(job):
        state = State(state_path, job)
        if not job["antigravity"] or not state.data.get("relay_active"):
            raise ValueError("没有待核对的 Antigravity 派发")
        relay.baseline(job, state)
        relay.finish_handoff(job, state, "上一次接力异常结束，已人工确认进程退出，请审核全部变更。", False)
        log("已标记交接待复核。请重新启动原任务，等待 Codex 审核")
        return 0


def run_job(executable, path, control=None):
    job = load_job(path)
    private_env = (job["reviewer"] or {}).get("api_key_env")
    state_path = path.parent / ".monitor-state" / f"{path.name}.json"
    with lock_job(state_path.with_suffix(".lock")), workspace_lock(job):
        state = State(state_path, job)
        if state.data.get("finished"):
            log("此任务已完成")
            return 0
        failures = 0

        def reset_backoff():
            # A reconnect or successful login alone does not prove polling recovered.
            nonlocal failures
            failures = 0

        while True:
            try:
                with AppServer(executable, job["socket"], private_env,
                               experimental_api=bool(job["codex_project_id"])) as server:
                    return supervise(server, job, state, control, on_progress=reset_backoff)
            except (ConnectionError, RpcError) as error:
                if state.data.get("dispatch") is not None:
                    raise ValueError("派发结果未确认，请先检查原会话，避免重复派发") from error
                if isinstance(error, RpcError) or failures >= 5:
                    raise
                failures += 1
                report(control, "reconnecting", f"{error}，将重新连接 ({failures}/5)")
                delay = min(60, 5 * 2 ** (failures - 1))
                if control:
                    if control.stop.wait(delay):
                        return MONITOR_PAUSED
                else:
                    time.sleep(delay)


def run_batch(executable, config, runner=run_job, *, data_dir=None):
    from dashboard.analytics import BatchJournal
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from dashboard.verification import run_check
    import worktrees

    batch = worktrees.Batch.model_validate_json(config.read_bytes())
    graph = batch.graph()
    root = (config.parent / Path(batch.cwd).expanduser()).resolve(strict=True)
    directory = root.parent / f".{root.name}-batch-{batch.id}"
    prefix = "monitor/" + batch.id
    tasks = {item.id: item for item in batch.tasks}
    rows = {key: {"path": str(directory / f"t{i}"), "branch": f"{prefix}/t{i}",
                  "depends_on": item.depends_on, "status": "pending"}
            for i, (key, item) in enumerate(tasks.items(), 1)}
    target = {"path": str(directory / "integration"), "branch": prefix + "/integration"}
    state = {"status": "preparing", "integration": target, "tasks": rows}
    control = RunControl(lambda *_: None)
    journal = BatchJournal(data_dir, batch, rows, write_checkpoint)

    def save():
        write_checkpoint(directory / "batch.json", state)

    def check(task, path, integrating=None):
        for argv in task.checks:
            result = run_check(argv, Path(path), control)
            if result["status"] != "passed":
                journal.record(integrating or task.id, "batch_check", {"result": result["status"]})
                raise ValueError(f"{task.id} 验收未通过（{result['status']}），请检查 {path}")

    def execute(task, row):
        path = Path(row["path"])
        job_path = directory / (path.name + ".json")
        write_checkpoint(job_path, {"cwd": str(path), "prompt": task.prompt(), "max_resumes": task.max_resumes,
                                    "antigravity": task.antigravity, "routing_type": task.routing_type})
        worker = RunControl(lambda kind, _, details: journal.record(task.id, kind, details))
        worker.stop = control.stop
        if control.is_stopping() or runner(executable, job_path, worker) != 0:
            raise ValueError(f"{task.id} 未正常完成，请核对任务检查点")
        with workspace_lock({"cwd": str(path)}):
            worktrees.verify(row, row["base"])
            worktrees.check_files(path, task)
            check(task, path)
            if control.is_stopping():
                raise ValueError("批次已停止")
            return worktrees.snapshot(row, task)

    with workspace_lock({"cwd": str(root)}):
        base = worktrees.baseline(root, prefix)
        if directory.exists():
            raise ValueError(f"批次目录已存在，禁止重复派发，请核对 {directory}")
        directory.mkdir(mode=0o700)
        target.update(base=base, head=base)
        save()
        log(f"批次现场 {directory}")
        running = {}
        ready = []
        integrated = []
        with journal, workspace_lock({"cwd": target["path"]}), ThreadPoolExecutor(max_workers=batch.workers) as pool:
            try:
                worktrees.create(root, target)
                state["status"] = "running"
                while graph.is_active():
                    ready.extend(graph.get_ready())
                    while ready and len(running) < batch.workers:
                        key = ready.pop(0)
                        row = rows[key]
                        worktrees.verify(target, target["head"], clean=True)
                        row.update(status="preparing", base=target["head"] if tasks[key].depends_on else base)
                        save()
                        worktrees.create(root, row)
                        row["status"] = "running"
                        save()
                        log(f"派发 {key} · {row['path']}")
                        journal.record(key, "monitoring", {"routing_type": tasks[key].routing_type})
                        running[pool.submit(execute, tasks[key], row)] = key
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in done:
                        key = running.pop(future)
                        row = rows[key]
                        row.update(status="integrating", commit=future.result())
                        journal.record(key, "integrating")
                        save()
                        with workspace_lock({"cwd": row["path"]}):
                            try:
                                target["head"] = worktrees.merge(target, row, tasks[key])
                            except worktrees.MergeConflict:
                                journal.record(key, "merge_conflict")
                                raise
                        integrated.append(key)
                        for accepted in integrated:
                            check(tasks[accepted], target["path"], key)
                        worktrees.verify(target, target["head"], clean=True)
                        row.update(status="integrated", integrated_at=target["head"])
                        save()
                        journal.record(key, "batch_result", {"state": "integrated"})
                        graph.done(key)
                        log(f"已集成并复测 {key}")
                if worktrees.git(root, "rev-parse", "HEAD") != base:
                    raise ValueError("原仓库 HEAD 已变化，请人工核对")
                state["status"] = "completed"
                save()
            except BaseException as error:
                control.stop.set()
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                state.update(status="manual", reason=reason)
                for row in rows.values():
                    if row["status"] == "pending":
                        row["status"] = "blocked"
                    elif row["status"] != "integrated":
                        row["status"] = "manual"
                save()
                log(f"批次停止，保留现场 {directory}，等待人工核对")
                raise
    log(f"全部验收通过，请核对本地集成分支 {target['branch']}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", default="codex", help="Codex CLI 可执行文件")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-agy", help="检查 agy 路径、版本与接力参数，不发送任务")
    batch = commands.add_parser("batch", help="在独立 worktree 并行执行并集成新任务")
    batch.add_argument("config", type=Path)
    batch.add_argument("--data-dir", type=Path, default=Path(".dashboard"), help="工作台统计目录")
    batch.add_argument("--allow-local-commits", required=True, action="store_true",
                       help="允许在新建的本地任务分支和集成分支上提交，不推送")
    run = commands.add_parser("run", help="前台监测一个任务")
    run.add_argument("config", type=Path)
    recover = commands.add_parser("recover-relay", help="确认 agy 已退出，保留变更并转交 Codex")
    recover.add_argument("config", type=Path)
    recover.add_argument("--confirmed-stopped", required=True, action="store_true")
    for command in ("status", "threads"):
        reader = commands.add_parser(command)
        reader.add_argument("--socket", type=Path, help="现有 App Server 的 Unix socket")
        if command == "status":
            reader.add_argument("--thread", help="同时显示指定 Codex 线程和回合状态")
    args = parser.parse_args()
    try:
        if args.command == "check-agy":
            print(json.dumps(relay.check_cli(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "recover-relay":
            return recover_relay(args.config.resolve())
        if args.command == "batch":
            return run_batch(args.codex, args.config.resolve(), data_dir=args.data_dir)
        if args.command == "run":
            return run_job(args.codex, args.config.resolve())
        with AppServer(args.codex, args.socket) as server:
            if args.command == "threads":
                result = server.call("thread/list", {
                    "limit": 30, "archived": False, "currentAccountOnly": True,
                    "sourceKinds": ["cli", "vscode", "exec", "appServer"],
                })
                output = [
                    {"id": t["id"], "name": t.get("name"), "cwd": t.get("cwd"),
                     "provider": t.get("modelProvider"), "status": t["status"]}
                    for t in result["data"]
                ]
            else:
                output = quota_summary(limits(server))
                if args.thread:
                    thread, turn = read_thread(server, args.thread)
                    output |= {"thread": thread["status"], "latest_turn": turn.get("status"),
                               "goal_status": goal_status(server, args.thread)}
            print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except KeyboardInterrupt:
        log("已停止监测")
        return 130
    except (OSError, ValueError, ServerError, KeyError, TypeError) as error:
        log(f"监测停止 · {error}")
        return 1


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
