import json
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import Mock, patch

import monitor
from dashboard.analytics import snapshot
from dashboard.store import Store


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8").strip()


class BatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "项目 repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / "共同.txt").write_text("start\n", encoding="utf-8")
        git(self.repo, "add", "共同.txt")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.store = Store(self.root / "统计")
        self.store.initialize()
        self.config = self.root / "batch.local.json"
        self.directory = self.root / ".项目 repo-batch-demo"

    def task(self, key, deps=(), name=None):
        name = name or key + ".txt"
        return dict(id=key, title=key, requirement=key, acceptance="文件存在", depends_on=list(deps),
                    files=[name], checks=[["python", "-c", f"from pathlib import Path; assert Path({name!r}).is_file()"]])

    def batch(self, tasks, runner, workers=2):
        self.config.write_text(json.dumps(dict(cwd=self.repo.name, id="demo", tasks=tasks, workers=workers)),
                               encoding="utf-8")
        return monitor.run_batch("fake", self.config, runner, data_dir=self.store.directory)

    def state(self):
        return json.loads((self.directory / "batch.json").read_text(encoding="utf-8"))

    def test_parallel_then_join_and_no_replay(self):
        barrier = Barrier(2, timeout=20)
        seen = {}
        lock = Lock()

        def runner(_, config, control):
            job = monitor.load_job(config)
            key = job["prompt"].splitlines()[0]
            cwd = Path(job["cwd"])
            with lock:
                seen[key] = cwd
            if key in ("a", "b"):
                barrier.wait()
                self.assertEqual(git(cwd, "rev-parse", "HEAD"), self.base)
                self.assertFalse((cwd / ("b.txt" if key == "a" else "a.txt")).exists())
            else:
                for name in ("a", "b"):
                    self.assertEqual((cwd / (name + ".txt")).read_text(encoding="utf-8"), name)
            (cwd / (key + ".txt")).write_text(key, encoding="utf-8")
            return 0

        tasks = [self.task("join", ["a", "b"]), self.task("a"), self.task("b")]
        self.assertEqual(self.batch(tasks, runner), 0)
        self.assertEqual(len(set(seen.values())), 3)
        stats = snapshot(self.store)["tasks"]
        self.assertEqual(len(stats), 3)
        self.assertTrue(all(t["counts"] == dict(runs=1, success=1, integrated=1, parallel=1) for t in stats))
        data = self.state()
        self.assertEqual(data["status"], "completed")
        self.assertTrue(all(row["status"] == "integrated" for row in data["tasks"].values()))
        self.assertTrue((self.directory / "integration/join.txt").exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertFalse(git(self.repo, "status", "--porcelain"))
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.batch(tasks, Mock(side_effect=AssertionError))

    def test_conflict_preserves_unmerged_index_and_blocks_dependent(self):
        barrier = Barrier(2, timeout=20)

        def runner(_, config, control):
            job = monitor.load_job(config)
            key = job["prompt"].splitlines()[0]
            self.assertIn(key, ("a", "b"))
            barrier.wait()
            (Path(job["cwd"]) / "共同.txt").write_text(key + "\n", encoding="utf-8")
            return 0

        tasks = [self.task(key, name="共同.txt") for key in ("a", "b")] + [self.task("c", ["a", "b"])]
        with self.assertRaisesRegex(ValueError, "合并冲突"):
            self.batch(tasks, runner)
        data = self.state()
        self.assertEqual(data["status"], "manual")
        self.assertEqual(data["tasks"]["c"]["status"], "blocked")
        counts = [t["counts"] for t in snapshot(self.store)["tasks"]]
        for key in ("blocked", "conflict", "integrated", "manual", "failure"):
            self.assertEqual(sum(c.get(key, 0) for c in counts), 1)
        self.assertEqual(sum(c.get("runs", 0) for c in counts), 2)
        self.assertTrue(git(self.directory / "integration", "ls-files", "--unmerged"))
        self.assertTrue(git(self.directory / "integration", "rev-parse", "MERGE_HEAD"))
        for key in ("a", "b"):
            row = data["tasks"][key]
            self.assertEqual(git(self.repo, "rev-parse", row["branch"]), row["commit"])
            self.assertEqual((Path(row["path"]) / "共同.txt").read_text(encoding="utf-8"), key + "\n")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_invalid_graph_rejected_before_worktree(self):
        a = self.task("a")
        for tasks in ([a, a], [self.task("a", ["a"])], [self.task("a", ["missing"])],
                      [self.task("a", ["b"]), self.task("b", ["a"])],
                      [a, self.task("b", ["a", "a"])], [a | {"checks": []}],
                      [a | {"files": ["../outside"]}], [a | {"files": ["C:/outside"]}]):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                self.batch(tasks, Mock(side_effect=AssertionError))
        self.assertFalse(self.directory.exists())

    def test_failed_check_blocks_downstream(self):
        task = self.task("a") | {"checks": [["python", "-c", "raise SystemExit(2)"]]}
        runner = Mock(return_value=0)
        with self.assertRaisesRegex(ValueError, "验收未通过"):
            self.batch([task, self.task("b", ["a"])], runner)
        runner.assert_called_once()
        self.assertEqual(self.state()["tasks"]["b"]["status"], "blocked")

    def test_unlisted_change_preserved_without_commit(self):
        def runner(_, config, control):
            cwd = Path(monitor.load_job(config)["cwd"])
            (cwd / "a.txt").write_text("ok")
            (cwd / "private.txt").write_text("extra")
            return 0

        with self.assertRaisesRegex(ValueError, "清单外"):
            self.batch([self.task("a")], runner)
        self.assertEqual(self.state()["status"], "manual")
        self.assertTrue((self.directory / "t1/private.txt").exists())
        self.assertEqual(git(self.directory / "t1", "rev-parse", "HEAD"), self.base)

    def test_interrupted_task_cannot_release_dependency(self):
        runner = Mock(return_value=monitor.MONITOR_PAUSED)
        with self.assertRaisesRegex(ValueError, "未正常完成"):
            self.batch([self.task("a"), self.task("b", ["a"])], runner)
        runner.assert_called_once()
        self.assertEqual(self.state()["tasks"]["b"]["status"], "blocked")

    def test_dirty_source_and_lock_rejected(self):
        with monitor.workspace_lock({"cwd": str(self.repo)}), self.assertRaises(ValueError):
            self.batch([self.task("a")], Mock(side_effect=AssertionError))
        (self.repo / "dirty").write_text("keep")
        with self.assertRaisesRegex(ValueError, "干净"):
            self.batch([self.task("a")], Mock(side_effect=AssertionError))
        self.assertFalse(self.directory.exists())

    def test_head_drift_stops_integration(self):
        def runner(_, config, control):
            cwd = Path(monitor.load_job(config)["cwd"])
            git(cwd, "commit", "--allow-empty", "-qm", "drift")
            return 0

        with self.assertRaisesRegex(ValueError, "HEAD"):
            self.batch([self.task("a")], runner)
        self.assertEqual(self.state()["integration"]["head"], self.base)

    def test_integration_recheck_blocks_even_after_task_passed(self):
        def runner(_, config, control):
            cwd = Path(monitor.load_job(config)["cwd"])
            (cwd / "a.txt").write_text("ok")
            return 0

        task = self.task("a") | {"checks": [["python", "-c",
                                            "from pathlib import Path; assert Path.cwd().name != 'integration'"]]}
        with self.assertRaisesRegex(ValueError, "验收未通过"):
            self.batch([task, self.task("b", ["a"])], runner)
        self.assertEqual(self.state()["tasks"]["b"]["status"], "blocked")
        self.assertTrue((self.directory / "integration/a.txt").exists())

    def test_journal_write_error_preserves_result(self):
        (self.store.directory / "batches").write_text("unavailable", encoding="utf-8")
        with self.assertLogs("dashboard.analytics", level="WARNING"):
            self.assertEqual(self.batch([self.task("read", name="共同.txt")], Mock(return_value=0)), 0)
        self.assertEqual(self.state()["status"], "completed")

    def test_real_job_path_with_simulated_client(self):
        from test_monitor import rate_limits
        thread = {"id": "T", "modelProvider": "openai", "cwd": str(self.directory / "t1"),
                  "status": {"type": "idle"}}
        server = Mock()
        server.call.side_effect = [{"account": {"type": "chatgpt"}}, rate_limits(short=10, allowed=True),
                                   {"thread": thread}, {"turn": {"id": "R"}}, {"thread": thread},
                                   {"data": [{"id": "R", "status": "completed"}]}, {"goal": None}]
        with patch("monitor.AppServer") as client:
            client.return_value.__enter__.return_value = server
            self.assertEqual(self.batch([self.task("read", name="共同.txt")], monitor.run_job), 0)
        task, = snapshot(self.store)["tasks"]
        self.assertEqual(task["counts"]["codex"], 1)
        self.assertNotIn("turn_id", json.dumps(task))
        self.assertEqual(server.call.call_args_list[2].args[1]["cwd"], thread["cwd"])
        self.assertTrue((self.directory / ".monitor-state/t1.json.json").exists())
