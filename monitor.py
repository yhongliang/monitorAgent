#!/usr/bin/env python3
"""Monitor one local Codex thread and continue it after verified quota recovery."""

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import os
import sys
from threading import Event
import time
from typing import Callable
import uuid

from app_server import AppServer, ConnectionError, RpcError, ServerError
from reviewer import review, validate_review


CONTINUE = (
    "请从当前会话的进度继续原任务。先检查工作区和已经完成的步骤，"
    "按原范围完成剩余任务并验证。遇到需要用户决定的事项时停止并报告。"
)
DEFAULTS = {
    "cwd": ".", "prompt": None, "thread_id": None, "continuation": CONTINUE,
    "socket": None, "allow_detached_resume": False, "poll_seconds": 30,
    "max_resumes": 4, "max_auto_resets": 0, "reserve_reset_cards": 1,
    "skip_card_within_seconds": 900, "reviewer": None,
}
RUN_OPTIONS = {"approvalPolicy": "never", "sandbox": "workspace-write"}
MONITOR_PAUSED = 75


class RunControl:
    """Communicate with a supervising service without changing the CLI workflow."""

    def __init__(self, observe: Callable[[str, str, dict], None], should_stop=None):
        self.observe = observe
        self.stop = Event()
        self.should_stop = should_stop

    def is_stopping(self):
        return self.stop.is_set() or (self.should_stop is not None and self.should_stop())


def log(message):
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}", flush=True)


def load_job(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.keys() - DEFAULTS.keys():
        raise ValueError("任务配置必须是对象，并且只能使用示例中列出的字段")
    job = DEFAULTS | raw
    for key in ("cwd", "prompt", "thread_id", "continuation", "socket"):
        value = job[key]
        if value is None and key in ("prompt", "thread_id", "socket"):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必须是非空字符串")
    if bool(job["prompt"]) == bool(job["thread_id"]):
        raise ValueError("prompt 与 thread_id 必须且只能配置一个")
    if type(job["allow_detached_resume"]) is not bool:
        raise ValueError("allow_detached_resume 必须是布尔值")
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
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self.data = {"fingerprint": fingerprint, "thread_id": job["thread_id"],
                     "resumes": 0, "reset_requests": 0}
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
            if self.data["fingerprint"] != fingerprint:
                raise ValueError("此配置已绑定其他任务。请用新的配置文件名开始")

    def save(self, **changes):
        self.data.update(changes)
        temp = self.path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(self.data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, self.path)
        if os.name != "nt":
            fd = os.open(self.path.parent, os.O_RDONLY)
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
        quota[k] and 0 <= quota[k]["usedPercent"] < 100 for k in ("short", "weekly")
    )


def bind_account(state, quota):
    account = quota["account"]
    previous = state.data.get("account")
    if previous and account != previous:
        raise ValueError("官方额度响应的账户与任务绑定账户不一致")
    if account and not previous:
        state.save(account=account)


def next_quota_delay(quota, now, poll):
    resets = [
        window["resetsAt"] for window in (quota["short"], quota["weekly"])
        if window and window["usedPercent"] >= 100
        and type(window.get("resetsAt")) is int and window["resetsAt"] > now
    ]
    # The slower exhausted window controls recovery. Recheck at least every 15 minutes
    # because the account can also be reset manually.
    return min(900, max(5, max(resets) - now + 2)) if resets else poll


def card_for_short_window(job, state, quota, now):
    short, weekly = quota["short"], quota["weekly"]
    if (
        state.get("reset_requests", 0) >= job["max_auto_resets"]
        or quota["allowed"] is not False
        or quota["blocked_type"] not in (None, "rate_limit_reached")
        or not quota["account"] or not short or not weekly
        or short["usedPercent"] < 100 or not 0 <= weekly["usedPercent"] < 100
        or type(short.get("resetsAt")) is not int
        or short["resetsAt"] - now <= job["skip_card_within_seconds"]
        or state.get("reset_window") == short["resetsAt"]
    ):
        return None
    cards = quota["cards"]
    count = cards.get("availableCount")
    if type(count) is not int or count <= job["reserve_reset_cards"]:
        return None
    # When the service lists individual cards, choose the earliest eligible expiration.
    items = cards.get("credits")
    if items is not None:
        eligible = [
            card for card in items if card.get("status") == "available"
            and card.get("resetType") == "codexRateLimits" and card.get("id")
            and (card.get("expiresAt") is None or card["expiresAt"] > now)
        ]
        if not eligible:
            return None
        first = min(eligible, key=lambda card: card.get("expiresAt") or float("inf"))
        return {"creditId": first["id"]}
    return {}


def redeem_if_allowed(server, job, state, quota, usage_limited, now, control=None):
    pending = state.data.get("pending_reset")
    if pending:
        if pending["account"] != quota["account"] or not job["max_auto_resets"]:
            raise ValueError("上次重置卡请求尚未确认，请核对账户与自动兑换配置")
    else:
        if not usage_limited:
            return False
        card = card_for_short_window(job, state.data, quota, now)
        if card is None:
            return False
        pending = {"account": quota["account"], "params": card | {
            "idempotencyKey": str(uuid.uuid4()),
        }}
        state.save(pending_reset=pending, reset_requests=state.data["reset_requests"] + 1,
                   reset_window=quota["short"]["resetsAt"])
    try:
        result = server.call("account/rateLimitResetCredit/consume", pending["params"])["outcome"]
    except RpcError as error:
        if error.code in (-32001, -32603):
            raise ConnectionError("重置卡结果暂未确认，将复用原幂等键") from error
        raise
    if result not in ("reset", "alreadyRedeemed", "nothingToReset", "noCredit"):
        raise ValueError("重置卡兑换返回未知状态，请检查账户的兑换记录")
    successes = state.data.get("reset_successes", 0) + (result in ("reset", "alreadyRedeemed"))
    state.save(pending_reset=None, reset_successes=successes)
    report(control, "reset", f"官方重置卡接口返回 {result}", outcome=result, reset_count=successes)
    return True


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


def goal_status(server, thread_id):
    goal = server.call("thread/goal/get", {"threadId": thread_id}).get("goal")
    return goal["status"] if goal else None


def dispatch_turn(server, job, state, thread_id, previous_turn, goal, fresh=False, control=None):
    initial = not previous_turn and goal != "usageLimited"
    if not fresh:
        options = {"threadId": thread_id, "cwd": job["cwd"]}
        thread = server.call("thread/resume", options | RUN_OPTIONS | {"excludeTurns": True})["thread"]
        ensure_thread(thread, job["cwd"])
        current, latest = read_thread(server, thread_id)
        if (current["status"]["type"] != "idle" or latest.get("id") != previous_turn
                or goal_status(server, thread_id) != goal):
            raise ConnectionError("线程状态已变化，将重新读取")
    if control and control.is_stopping():
        return False
    resumes = state.data["resumes"] + (not initial)
    state.save(thread_id=thread_id, dispatch={"previous_turn": previous_turn}, resumes=resumes)
    if goal == "usageLimited":
        server.call("thread/goal/set", {"threadId": thread_id, "status": "active"})
        state.save(dispatch=None)
        report(control, "running", "已恢复额度受限的 Codex Goal", thread_id=thread_id, resumes=resumes)
        return True
    turn = server.call("turn/start", {
        "threadId": thread_id,
        "approvalPolicy": "never",
        "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False},
        "input": [{"type": "text", "text": job["prompt"] if initial else job["continuation"]}],
    })["turn"]
    state.save(dispatch=None, expected_turn=turn["id"], previous_turn=previous_turn,
               expected_deadline=time.time() + 120)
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


def supervise(server, job, state, control=None):
    thread_id = state.data["thread_id"]
    if control:
        control.observe("synced", "已读取执行状态", {"thread_id": thread_id,
                        "resumes": state.data["resumes"],
                        "reset_count": state.data.get("reset_successes", 0)})
    if state.data.get("dispatch"):
        raise ValueError("上次派发结果未确认，请先检查会话，避免重复发出指令")
    account = server.call("account/read", {"refreshToken": False})
    if (account.get("account") or {}).get("type") != "chatgpt":
        raise ValueError("请用 ChatGPT 账户登录 Codex CLI，确认当前 App Server 的登录方式")
    last_notice = None
    while True:
        turn = {}
        goal = None
        if control and control.is_stopping() and not thread_id:
            return MONITOR_PAUSED
        if thread_id:
            thread, turn = read_thread(server, thread_id)
            ensure_thread(thread, job["cwd"])
            status = thread["status"]["type"]
            if status == "active":
                flags = thread["status"].get("activeFlags") or []
                notice = "等待用户审批或输入" if flags else "Codex 正在运行"
                if last_notice != notice:
                    report(control, "approval" if flags else "running", notice, thread_id=thread_id)
                    last_notice = notice
                time.sleep(job["poll_seconds"])
                continue
            if status not in ("idle", "notLoaded") or turn.get("status") == "inProgress":
                raise ValueError("线程的运行状态需要人工检查")
            goal = goal_status(server, thread_id)
            expected = state.data.get("expected_turn")
            if expected:
                if turn.get("id") == expected or (turn and turn["id"] != state.data.get("previous_turn")):
                    state.save(expected_turn=None)
                elif time.time() < state.data["expected_deadline"]:
                    time.sleep(job["poll_seconds"])
                    continue
                else:
                    raise ValueError("无法确认上一回合的结果，请检查会话")

        usage_limited = goal == "usageLimited" or (goal is None and usage_interrupted(turn))
        stopping = control and control.is_stopping()
        if stopping and not (goal == "complete" or (turn.get("status") == "completed" and not goal)):
            return MONITOR_PAUSED
        if state.data.get("pending_reset"):
            quota = limits(server)
            bind_account(state, quota)
            if control and control.is_stopping():
                return MONITOR_PAUSED
            redeem_if_allowed(server, job, state, quota, usage_limited, int(time.time()), control)
            continue
        if goal in ("paused", "blocked", "budgetLimited"):
            announce(job, goal, f"Codex Goal 状态为 {goal}，监测已停止", turn=turn, control=control)
            return 2
        if goal == "complete" or (turn.get("status") == "completed" and not goal):
            announce(job, "completed", "Codex 回合已完成，请在会话中查看结果", turn=turn, control=control)
            state.save(finished=True)
            return 0
        if goal == "active" and not usage_limited:
            # Give the native Goals dispatcher the opportunity to start subsequent turns.
            if last_notice != "goal":
                report(control, "running", "Codex Goal 仍处于活动状态")
                last_notice = "goal"
            time.sleep(job["poll_seconds"])
            continue
        if not usage_limited and (turn or not job["prompt"]):
            announce(job, "manual_check", "任务需要人工检查，监测已停止", turn=turn, control=control)
            return 2
        if usage_limited and state.data["resumes"] >= job["max_resumes"]:
            announce(job, "resume_limit", "已达到本任务的自动续跑次数上限", turn=turn, control=control)
            return 2

        quota = limits(server)
        bind_account(state, quota)
        now = int(time.time())
        if control and control.is_stopping():
            return MONITOR_PAUSED
        marker = turn.get("id") or ("goal" if usage_limited else None)
        if marker and state.data.get("limit_marker") != marker:
            state.save(limit_marker=marker, retry_after=now + 90)
        if redeem_if_allowed(server, job, state, quota, usage_limited, now, control):
            continue
        remaining_delay = state.data.get("retry_after", 0) - now if usage_limited else 0
        if not permits_work(quota) or remaining_delay > 0:
            notice = "verifying_quota" if permits_work(quota) else "waiting_for_quota"
            delay = next_quota_delay(quota, now, job["poll_seconds"])
            if permits_work(quota):
                delay = min(delay, max(5, remaining_delay))
            if last_notice != notice:
                announce(job, notice, f"等候额度确认 {json.dumps(quota_summary(quota), ensure_ascii=False)}",
                         quota=quota, turn=turn, control=control, next_check_at=now + delay)
                last_notice = notice
            elif control:
                control.observe("quota_check", "额度已复查", {"quota": quota_summary(quota),
                                                           "next_check_at": now + delay})
            if control:
                control.stop.wait(delay)
            else:
                time.sleep(delay)
            continue

        fresh = not thread_id
        if fresh:
            thread = server.call("thread/start", RUN_OPTIONS | {"cwd": job["cwd"]})["thread"]
            ensure_thread(thread, job["cwd"])
            thread_id = thread["id"]
        if control and control.is_stopping():
            return MONITOR_PAUSED
        if not dispatch_turn(server, job, state, thread_id, turn.get("id"), goal, fresh=fresh, control=control):
            return MONITOR_PAUSED
        last_notice = None


def run_job(executable, path, control=None):
    job = load_job(path)
    private_env = (job["reviewer"] or {}).get("api_key_env")
    state_path = path.parent / ".monitor-state" / f"{path.name}.json"
    with lock_job(state_path.with_suffix(".lock")):
        state = State(state_path, job)
        if state.data.get("finished"):
            log("此任务已完成")
            return 0
        failures = 0
        while True:
            try:
                with AppServer(executable, job["socket"], private_env) as server:
                    return supervise(server, job, state, control)
            except (ConnectionError, RpcError) as error:
                if state.data.get("dispatch"):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", default="codex", help="Codex CLI 可执行文件")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="前台监测一个任务")
    run.add_argument("config", type=Path)
    for command in ("status", "threads"):
        reader = commands.add_parser(command)
        reader.add_argument("--socket", type=Path, help="现有 App Server 的 Unix socket")
        if command == "status":
            reader.add_argument("--thread", help="同时显示指定 Codex 线程和回合状态")
    args = parser.parse_args()
    try:
        if args.command == "run":
            return run_job(args.codex, args.config.resolve())
        with AppServer(args.codex, args.socket) as server:
            if args.command == "threads":
                result = server.call("thread/list", {
                    "limit": 30, "archived": False, "currentAccountOnly": True,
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
