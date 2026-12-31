"""Read-only analysis of queue events and optional local batch journals."""

from collections import Counter
import json
import logging
import time
from uuid import uuid4


def event(index, at, kind, details):
    # Never copy free text, prompts, thread IDs, check output or account snapshots.
    if not isinstance(details, dict) or not 0 <= at < 253402300800:
        raise ValueError("无效统计事件")
    item = dict(id=index, at=at, kind=kind)
    if kind == "running":
        item["dispatch"] = bool(details.get("turn_id") or details.get("goal_resume"))
    for key in ("state", "result", "agent", "routing_type", "review", "valid"):
        if isinstance(details.get(key), (str, bool)):
            item[key] = details[key]
    for key in ("short", "weekly"):
        window = (details.get("quota") or {}).get(key) or {}
        used = window.get("usedPercent", details.get("windows", {}).get(key))
        if type(used) in (int, float) and 0 <= used <= 100:
            item[key] = used
    return item


class BatchJournal:
    """One writer per task. Flush only after all workers have stopped."""

    def __init__(self, directory, batch, rows, write):
        self.write = write
        self.directory = directory
        self.batch = batch
        self.rows = rows
        self.events = {key: [] for key in rows}
        self.incomplete = False

    def record(self, key, kind, details=None):
        if self.directory is None or kind in ("quota_check", "synced", "review"):
            return
        try:
            items = self.events[key]
            items.append(event(len(items) + 1, time.time(), kind, details or {}))
        except Exception:
            self.incomplete = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.directory is None:
            return
        try:
            directory = self.directory.expanduser() / "batches"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            tasks = []
            for task in self.batch.tasks:
                key = task.id
                status = self.rows[key]["status"]
                if status != "integrated":
                    self.record(key, "batch_result", {"state": status})
                tasks.append(dict(key=key, events=self.events[key]))
            self.write(directory / f"{uuid4().hex}.json",
                       dict(batch=self.batch.id, workers=self.batch.workers,
                            incomplete=self.incomplete, tasks=tasks))
        except Exception:
            # This must never replace a batch exception or change the exit code.
            logging.getLogger(__name__).warning("并行统计未保存，请以批次检查点为准")


def analyze(job_id, title, events, workers=None):
    counts = Counter()
    durations = []
    waits = []
    start = waiting = None
    wait = 0
    first_review = None
    failed_check = False
    previous = None
    monotonic = True
    for item in events:
        kind, at = item["kind"], item["at"]
        if previous is not None and at < previous:
            monotonic = False
        previous = at
        if kind == "monitoring":
            monotonic = True
            counts["runs"] += 1
            start, waiting, wait = at, None, 0
        if kind in ("waiting_for_quota", "verifying_quota") and start is not None and waiting is None:
            waiting = at
        if waiting is not None and kind in ("running", "approval", "relay_started", "relay_review",
                                            "reconnecting", "manual_check", "completed", "finished",
                                            "integrating", "batch_result"):
            wait += at - waiting
            waiting = None
        if kind in ("interrupted", "resumed_after_restart"):
            start = waiting = None
        if kind in ("finished", "batch_result") and start is not None:
            outcome = item.get("state")
            if outcome in ("completed", "integrated"):
                counts["success"] += 1
            elif outcome == "error" or (outcome == "manual" and failed_check):
                counts["failure"] += 1
            if monotonic and 0 <= wait <= at - start:
                durations.append(at - start)
                waits.append(wait)
            start = None
        if kind == "merge_conflict":
            counts["conflict"] += 1
            failed_check = True
        if kind == "batch_check" and item.get("result") in ("failed", "timeout", "unavailable"):
            failed_check = True
        if item.get("dispatch"):
            counts["codex"] += 1
        if kind == "relay_started":
            counts["agy"] += 1
        if kind == "relay_finished":
            if item.get("valid") is True:
                counts["reports"] += 1
            elif "valid" not in item:
                counts["unknown_reports"] += 1
        if kind == "relay_review":
            counts["reviews"] += 1
            if "review" not in item:
                counts["legacy_reviews"] += 1
            if first_review is None:
                first_review = False
        if item.get("review") == "passed":
            counts["passed"] += 1
            if counts["reviews"] == 1:
                first_review = True
        if item.get("review") == "unconfirmed" or (
                kind in ("verification", "acceptance", "batch_check") and item.get("result") == "failed"):
            counts["rework"] += 1
        if kind == "batch_result" and item.get("state") in ("integrated", "manual", "blocked"):
            counts[item["state"]] += 1
    if counts["agy"] > sum(e["kind"] == "relay_finished" for e in events):
        counts["unknown_reports"] += 1
    if first_review is not None:
        counts["reviewed"] = 1
        counts["first_pass"] = int(first_review)
    if workers:
        counts["parallel"] = counts["runs"]
    return dict(id=job_id, title=title, workers=workers, events=events, counts=dict(counts),
                samples=len(durations), seconds=sum(durations), wait=sum(waits))


def read_batch(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if type(data["workers"]) is not int or not 1 <= data["workers"] <= 8 or type(data["incomplete"]) is not bool:
        raise ValueError("无效批次统计")
    tasks = []
    for task in data["tasks"]:
        items = []
        for i, raw in enumerate(task["events"], 1):
            if not isinstance(raw["kind"], str) or raw["id"] != i:
                raise ValueError("无效批次事件")
            details = raw | {"windows": raw, "goal_resume": raw.get("dispatch") is True}
            items.append(event(i, raw["at"], raw["kind"], details))
        if not items:
            raise ValueError("缺少批次事件")
        tasks.append(analyze(f"{path.stem}/{task['key']}", f"{data['batch']} / {task['key']}",
                             items, data["workers"]))
    return tasks, data["incomplete"]


def snapshot(store):
    jobs = {}
    incomplete = False
    with store.connect() as con:
        rows = con.execute("""SELECT e.id, job_id, title, occurred_at, kind, details
                              FROM events e JOIN jobs j ON j.id=e.job_id ORDER BY e.id""").fetchall()
    for row in rows:
        try:
            item = event(row["id"], row["occurred_at"], row["kind"], json.loads(row["details"]))
            jobs.setdefault((row["job_id"], row["title"]), []).append(item)
        except (ValueError, TypeError, AttributeError):
            incomplete = True
    tasks = [analyze(key, title, items) for (key, title), items in jobs.items()
             if any(e["kind"] == "monitoring" for e in items)]
    directory = store.directory / "batches"
    if directory.exists() and not directory.is_dir():
        incomplete = True
    for path in directory.glob("*.json"):
        try:
            batch, partial = read_batch(path)
            incomplete |= partial
            tasks.extend(batch)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            incomplete = True
    tasks.sort(key=lambda task: task["events"][-1]["at"], reverse=True)
    return dict(tasks=tasks, incomplete=incomplete, at=time.time())
