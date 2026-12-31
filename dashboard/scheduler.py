"""One local scheduler and a cooperative monitor worker."""

import json
import logging
import os
from pathlib import Path
from threading import Event, Thread
import time

from app_server import AppServer
from dashboard.plan_runs import DocumentConflict, verify_documents
from dashboard.store import Store
from dashboard.verification import verify_stage
from monitor import MONITOR_PAUSED, RunControl, limits, quota_summary, run_job


logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, store: Store, executable: str, runner=run_job, quota_reader=None):
        self.store = store
        self.executable = executable
        self.runner = runner
        self.quota_reader = quota_reader or self.read_quota
        self.signal = Event()
        self.stopping = Event()
        self.active = None
        self.quota_thread = None
        self.next_quota = 0.0

    def open(self):
        self.store.recover(time.time())
        self.thread = Thread(target=self.loop, name="dashboard-scheduler", daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        self.signal.set()
        self.thread.join(timeout=4)

    def notify(self):
        self.signal.set()

    def loop(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("无法刷新本地任务队列")
            self.signal.wait(1)
            self.signal.clear()
        if self.active:
            _, worker, control = self.active
            control.stop.set()
            worker.join(timeout=3)

    def tick(self):
        now = time.time()
        self.store.advance(now)
        if self.active:
            job_id, worker, control = self.active
            if worker.is_alive():
                if self.store.should_stop(job_id, now):
                    control.stop.set()
            else:
                self.active = None
        if not self.active and not self.stopping.is_set():
            claim = self.store.claim(now)
            if claim:
                job_id, config = claim
                control = RunControl(
                    lambda kind, message, data: self.observe(job_id, kind, message, data),
                    should_stop=lambda: self.store.should_stop(job_id, time.time()),
                    before_dispatch=lambda: verify_documents(self.store, job_id, config["cwd"]),
                    retry_interrupted_turn=config.pop("retry_interrupted_turn", None),
                )
                worker = Thread(target=self.run, args=(job_id, config, control),
                                name="dashboard-monitor", daemon=True)
                self.active = job_id, worker, control
                worker.start()
        if (not self.quota_thread or not self.quota_thread.is_alive()) and time.monotonic() >= self.next_quota:
            self.next_quota = time.monotonic() + 60
            self.quota_thread = Thread(target=self.poll_quota, name="dashboard-quota", daemon=True)
            self.quota_thread.start()

    def observe(self, job_id, kind, message, data):
        if kind == "waiting_for_quota":
            quota = data["quota"]
            exhausted = [label for key, label in (("short", "5 小时额度"), ("weekly", "周额度"))
                         if type((quota.get(key) or {}).get("usedPercent")) in (int, float)
                         and quota[key]["usedPercent"] >= 100]
            reason = "、".join(exhausted) + "已耗尽" if exhausted else "官方额度暂不可用"
            message = reason + "，等待下一次检查"
        elif kind == "verifying_quota":
            message = "额度已恢复，正在确认续跑条件"
        self.store.progress(job_id, time.time(), kind, message, data)

    def write_config(self, job_id, config) -> Path:
        directory = self.store.directory / "jobs"
        directory.mkdir(exist_ok=True, mode=0o700)
        path = directory / f"{job_id}.local.json"
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != config:
                raise ValueError("任务配置与已保存的执行状态不一致")
            return path
        temporary = path.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(config, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        return path

    def run(self, job_id, config, control):
        document_issues = None
        verification = None
        try:
            path = self.write_config(job_id, config)
            code = self.runner(self.executable, path, control)
            status, message = {
                0: ("completed", "任务已结束"),
                2: ("attention", "需要检查 Codex 会话"),
                MONITOR_PAUSED: ("paused", "已暂停自动派发，已保留任务进度"),
            }.get(code, ("error", f"监测器退出，退出码 {code}"))
            if code == 0:
                verification = verify_stage(self.store, job_id, config["cwd"], control)
        except DocumentConflict as error:
            status, message = "attention", str(error)
            document_issues = error.issues
        except Exception as error:
            logger.exception("任务监测失败")
            status = "attention" if "派发结果未确认" in str(error) else "error"
            message = str(error)[:500] or "监测器异常结束"
        try:
            self.store.finish(job_id, time.time(), status, message, document_issues=document_issues,
                              verification=verification)
        finally:
            self.notify()

    def read_quota(self):
        with AppServer(self.executable) as server:
            return quota_summary(limits(server))

    def poll_quota(self):
        try:
            data = self.quota_reader()
        except Exception as error:
            self.store.save_quota(time.time(), error=str(error)[:400] or "额度暂不可用")
        else:
            self.store.save_quota(time.time(), data=data)
