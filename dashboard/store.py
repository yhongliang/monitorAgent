"""Persistent task queue, scheduling transitions and event history."""

from contextlib import contextmanager, closing
import json
from pathlib import Path
import sqlite3
import uuid

from dashboard.models import JobInput, Schedule, next_window, utc_iso


RUNNING = ("monitoring", "pausing")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    cwd TEXT NOT NULL,
    config TEXT NOT NULL,
    schedule TEXT NOT NULL,
    monitor_state TEXT NOT NULL,
    codex_state TEXT NOT NULL DEFAULT 'idle',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_start_at REAL,
    next_check_at REAL,
    window_end_at REAL,
    queued_at REAL,
    thread_id TEXT,
    resumes INTEGER NOT NULL DEFAULT 0,
    reset_count INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(monitor_state, queued_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    occurred_at REAL NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id DESC);
CREATE TABLE IF NOT EXISTS quota (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT,
    fetched_at REAL,
    error TEXT
);
INSERT OR IGNORE INTO quota(id) VALUES (1);
"""


class MissingJob(ValueError):
    pass


class JobConflict(ValueError):
    pass


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def public_job(row):
    result = dict(row)
    config = json.loads(result.pop("config"))
    result["schedule"] = json.loads(result["schedule"])
    result["limits"] = {"max_resumes": config["max_resumes"], "max_auto_resets": 0,
                        "reserve_reset_cards": config.get("reserve_reset_cards", 1)}
    result["reviewer_model"] = (config.get("reviewer") or {}).get("model")
    result["source"] = "existing" if config.get("thread_id") else "new"
    for key in ("created_at", "updated_at", "next_start_at", "next_check_at", "window_end_at", "queued_at"):
        result[key] = utc_iso(result[key])
    return result


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "control.sqlite3"

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=8)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(SCHEMA)

    @staticmethod
    def _job(con, job_id):
        row = con.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise MissingJob("未找到该任务")
        return row

    @staticmethod
    def _event(con, job_id, now, kind, message, detail=None):
        con.execute(
            "INSERT INTO events(job_id, occurred_at, kind, message, details) VALUES (?, ?, ?, ?, ?)",
            (job_id, now, kind, message, json_text(detail or {})),
        )

    def list_jobs(self):
        with self.connect() as con:
            return [public_job(row) for row in con.execute("SELECT * FROM jobs ORDER BY created_at DESC, id")]

    def job(self, job_id):
        with self.connect() as con:
            return public_job(self._job(con, job_id))

    def events(self, job_id, limit):
        with self.connect() as con:
            self._job(con, job_id)
            rows = con.execute(
                "SELECT id, occurred_at, kind, message, details FROM events WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            )
            return [dict(row) | {"occurred_at": utc_iso(row["occurred_at"]), "details": json.loads(row["details"])}
                    for row in rows]

    def create(self, data: JobInput, now):
        job_id = str(uuid.uuid4())
        window = next_window(data.schedule, now)
        with self.connect(write=True) as con:
            con.execute(
                """INSERT INTO jobs(id,title,cwd,config,schedule,monitor_state,created_at,updated_at,
                                    next_start_at,thread_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (job_id, data.title, data.cwd, json_text(data.monitor_config()),
                 json_text(data.schedule.model_dump()), "scheduled" if window else "draft",
                 now, now, window[0] if window else None, data.thread_id),
            )
            self._event(con, job_id, now, "created", "已创建任务并保存排期" if window else "已创建任务")
            return public_job(self._job(con, job_id))

    def edit_schedule(self, job_id, schedule: Schedule, now):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = row["monitor_state"]
            if status in (*RUNNING, "queued", "completed"):
                raise JobConflict("请在任务离开执行队列后编辑排期")
            window = next_window(schedule, now)
            if status in ("draft", "scheduled"):
                status = "scheduled" if window else "draft"
            next_start = window[0] if status == "scheduled" else None
            con.execute(
                "UPDATE jobs SET schedule=?,monitor_state=?,next_start_at=?,updated_at=? WHERE id=?",
                (json_text(schedule.model_dump()), status, next_start, now, job_id),
            )
            self._event(con, job_id, now, "schedule", "已更新排期")
            return public_job(self._job(con, job_id))

    def action(self, job_id, action, now):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = row["monitor_state"]
            if status == "completed":
                raise JobConflict("任务已完成。请为下一轮工作创建新任务")
            if action in ("start", "enable") and status in (*RUNNING, "queued"):
                raise JobConflict("该任务已在队列或正在监测")
            queued_at = None
            next_start = None
            window_end = None
            stop_reason = None
            if action == "start":
                status, queued_at = "queued", now
                message = "操作者已请求立即监测，任务进入队列"
            elif action == "enable":
                schedule = Schedule.model_validate_json(row["schedule"])
                window = next_window(schedule, now)
                if not window:
                    raise JobConflict("请先设置一次预约或每日窗口")
                if window[1] <= now:
                    raise JobConflict("该预约窗口已结束，请修改排期")
                status, next_start = "scheduled", window[0]
                message = "操作者已重新启用排期"
            else:
                if status in ("paused", "pausing"):
                    return public_job(row)
                status = "pausing" if status == "monitoring" else "paused"
                stop_reason = "manual" if status == "pausing" else None
                message = "已请求暂停，等待当前回合结束" if status == "pausing" else "已暂停监测与排期"
            con.execute(
                """UPDATE jobs SET monitor_state=?,queued_at=?,next_start_at=?,window_end_at=?,
                          next_check_at=NULL,stop_reason=?,updated_at=? WHERE id=?""",
                (status, queued_at, next_start, window_end, stop_reason, now, job_id),
            )
            self._event(con, job_id, now, action, message)
            return public_job(self._job(con, job_id))

    def recover(self, now):
        with self.connect(write=True) as con:
            for row in con.execute("SELECT id FROM jobs WHERE monitor_state IN ('monitoring','pausing')"):
                con.execute(
                    """UPDATE jobs SET monitor_state='attention',codex_state='unknown',next_check_at=NULL,
                              window_end_at=NULL,stop_reason=NULL,updated_at=? WHERE id=?""",
                    (now, row["id"]),
                )
                self._event(con, row["id"], now, "interrupted", "服务重启。请先核对 Codex 会话后再恢复")

    def advance(self, now):
        with self.connect(write=True) as con:
            rows = con.execute(
                """SELECT * FROM jobs WHERE
                       (monitor_state='scheduled' AND next_start_at <= ?) OR
                       (monitor_state IN ('queued','monitoring') AND window_end_at <= ?)""",
                (now, now),
            ).fetchall()
            for row in rows:
                self._advance_job(con, row, now)

    def _advance_job(self, con, row, now):
        job_id = row["id"]
        schedule = Schedule.model_validate_json(row["schedule"])
        if row["monitor_state"] == "monitoring":
            con.execute(
                "UPDATE jobs SET monitor_state='pausing',stop_reason='window',updated_at=? WHERE id=?",
                (now, job_id),
            )
            self._event(con, job_id, now, "window_closed", "监测窗口结束，等待当前回合结束")
            return
        start, end = next_window(schedule, now)
        if start > now:
            con.execute(
                """UPDATE jobs SET monitor_state='scheduled',next_start_at=?,window_end_at=NULL,queued_at=NULL,
                          updated_at=? WHERE id=?""",
                (start, now, job_id),
            )
            self._event(con, job_id, now, "window_missed", "上一个窗口已结束，等待下一次排期")
        elif end <= now:
            con.execute(
                """UPDATE jobs SET monitor_state='attention',next_start_at=NULL,window_end_at=NULL,
                          queued_at=NULL,updated_at=? WHERE id=?""",
                (now, job_id),
            )
            self._event(con, job_id, now, "window_missed", "预约窗口已结束，请重新安排或立即监测")
        else:
            con.execute(
                """UPDATE jobs SET monitor_state='queued',next_start_at=NULL,window_end_at=?,
                          queued_at=?,updated_at=? WHERE id=?""",
                (end, now, now, job_id),
            )
            self._event(con, job_id, now, "queued", "监测窗口已开放，任务进入队列")

    def claim(self, now):
        with self.connect(write=True) as con:
            if con.execute("SELECT 1 FROM jobs WHERE monitor_state IN ('monitoring','pausing') LIMIT 1").fetchone():
                return None
            row = con.execute(
                """SELECT id,config FROM jobs WHERE monitor_state='queued'
                      AND (window_end_at IS NULL OR window_end_at > ?) ORDER BY queued_at,created_at,id LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE jobs SET monitor_state='monitoring',queued_at=NULL,updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            self._event(con, row["id"], now, "monitoring", "监测器已领取任务")
            return row["id"], json.loads(row["config"])

    def should_stop(self, job_id, now):
        with self.connect() as con:
            row = self._job(con, job_id)
            deadline = row["window_end_at"]
            return row["monitor_state"] == "pausing" or (deadline is not None and deadline <= now)

    def progress(self, job_id, now, kind, message, details):
        codex = {
            "running": "running", "approval": "approval", "waiting_for_quota": "quota",
            "verifying_quota": "quota", "completed": "completed", "reconnecting": "reconnecting",
            "manual_check": "attention", "resume_limit": "attention", "paused": "attention",
            "blocked": "attention", "budgetLimited": "attention",
        }.get(kind)
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            reset_count = max(row["reset_count"], details.get("reset_count", 0))
            next_check = details.get("next_check_at", row["next_check_at"] if kind in ("review", "reset") else None)
            con.execute(
                """UPDATE jobs SET codex_state=?,thread_id=?,resumes=?,reset_count=?,next_check_at=?,updated_at=?
                   WHERE id=?""",
                (codex or row["codex_state"], details.get("thread_id", row["thread_id"]),
                 details.get("resumes", row["resumes"]), reset_count, next_check, now, job_id),
            )
            if "quota" in details:
                con.execute(
                    "UPDATE quota SET data=?,fetched_at=?,error=NULL WHERE id=1",
                    (json_text(details["quota"]), now),
                )
            if kind not in ("quota_check", "synced"):
                self._event(con, job_id, now, kind, message, details)

    def finish(self, job_id, now, outcome, message):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = outcome
            next_start = None
            codex = row["codex_state"]
            expired = row["window_end_at"] is not None and row["window_end_at"] <= now
            if outcome == "paused" and (row["stop_reason"] == "window" or expired):
                schedule = Schedule.model_validate_json(row["schedule"])
                if schedule.mode == "daily":
                    start, _ = next_window(schedule, now)
                    status, next_start = "scheduled", start
                    message = "监测窗口已关闭，已保留进度并等待下一窗口"
                else:
                    status = "attention"
                    message = "本次窗口已关闭，已保留进度"
            if outcome == "completed":
                codex = "completed"
            elif outcome in ("attention", "error") and codex not in ("attention", "unknown"):
                codex = "attention"
            con.execute(
                """UPDATE jobs SET monitor_state=?,codex_state=?,next_start_at=?,next_check_at=NULL,
                          window_end_at=NULL,stop_reason=NULL,updated_at=? WHERE id=?""",
                (status, codex, next_start, now, job_id),
            )
            self._event(con, job_id, now, "finished", message, {"state": status})

    def save_quota(self, now, data=None, error=None):
        with self.connect(write=True) as con:
            if data is None:
                con.execute("UPDATE quota SET error = ? WHERE id=1", (error,))
            else:
                con.execute(
                    "UPDATE quota SET data=?,fetched_at=?,error=NULL WHERE id=1",
                    (json_text(data), now),
                )

    def quota(self):
        with self.connect() as con:
            row = con.execute("SELECT data,fetched_at,error FROM quota WHERE id=1").fetchone()
            return {
                "data": json.loads(row["data"]) if row["data"] else None,
                "fetched_at": utc_iso(row["fetched_at"]), "error": row["error"],
            }
