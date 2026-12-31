"""Dashboard release rehearsal with isolated directories and no live clients."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dashboard import backup
from dashboard.models import JobInput
from dashboard.scheduler import Scheduler
from dashboard.store import Store
from monitor import State, lock_job


class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "数据 #1"
        self.copy = self.root / "升级前 备份"
        self.target = self.root / "还原"
        self.store = Store(self.source)
        self.store.initialize()
        self.job = JobInput(title="跨夜任务", cwd=str(self.root), prompt="模拟指令", antigravity=True,
                            routing_type="tests", resume_until_complete=True)

    def test_upgrade_rollback_preserves_data_and_unknown_dispatch(self):
        key = self.store.create(self.job, 1, start=True)["id"]
        _, config = self.store.claim(2)
        path = Scheduler(self.store, "unused").write_config(key, config)
        state = path.parent / ".monitor-state" / (path.name + ".json")
        state.parent.mkdir()
        State(state, config).save(dispatch={"previous_turn": None}, relay_count=2)
        state.with_suffix(".lock").touch()
        self.store.progress(key, 3, "waiting_for_quota", "等待", {})
        self.store.save_quota(4, {"allowed": False})
        (self.source / "batches").mkdir()
        (self.source / "batches" / "sample.json").write_text('{"tasks":[]}', encoding="utf-8")
        (self.source / "planner.local.json").write_text('{"model":"offline"}', encoding="utf-8")
        with self.store.connect(write=True) as con:
            con.execute("INSERT INTO projects(id,cwd,path_key) VALUES('p','test','test')")
            con.execute("INSERT INTO plan_drafts VALUES('d','p',1,'{}',1)")
            con.execute("INSERT INTO session_guards VALUES('t','test','test','test',1,1,'{}',5,1)")
        result = backup.create(self.source, self.copy)
        self.assertEqual(result, dict(files=5, jobs=1, events=3, pending_jobs=1, enabled_guards=1))
        self.assertEqual(backup.verify(self.copy), result)
        self.assertEqual(backup.restore(self.copy, self.target), result)
        self.assertFalse((self.target / "dashboard.lock").exists())
        self.assertFalse((self.target / state.relative_to(self.source).with_suffix(".lock")).exists())
        for file in (path, state, self.source / "batches/sample.json", self.source / "planner.local.json"):
            self.assertEqual((self.target / file.relative_to(self.source)).read_bytes(), file.read_bytes())

        upgraded = Store(self.target)
        upgraded.initialize()
        upgraded.initialize()
        self.assertEqual(upgraded.job(key), self.store.job(key))
        self.assertEqual(upgraded.events(key, 10), self.store.events(key, 10))
        self.assertEqual(upgraded.quota(), self.store.quota())
        with upgraded.connect() as con:
            self.assertEqual(con.execute("SELECT version FROM plan_drafts").fetchone()[0], 1)
        upgraded.recover(5)
        self.assertIsNone(upgraded.claim(6))
        self.assertEqual(upgraded.job(key)["monitor_state"], "attention")
        upgraded.create(self.job, 7)
        rollback = self.root / "回退"
        backup.restore(self.copy, rollback)
        rolled_back = Store(rollback)
        rolled_back.initialize()
        self.assertEqual(rolled_back.list_jobs(), self.store.list_jobs())
        self.assertEqual(rolled_back.events(key, 10), self.store.events(key, 10))
        self.assertEqual(len(upgraded.list_jobs()), 2)
        self.assertEqual(backup.verify(self.copy), result)

    def test_sqlite_backup_includes_committed_wal(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("UPDATE quota SET data='{}', fetched_at=123")
            db.commit()
            self.assertGreater((self.source / "control.sqlite3-wal").stat().st_size, 0)
            backup.create(self.source, self.copy)
        self.assertEqual(list((self.copy / "data").iterdir()), [self.copy / "data/control.sqlite3"])
        backup.restore(self.copy, self.target)
        self.assertEqual(Store(self.target).quota(), self.store.quota())

    def test_held_service_lock_blocks_backup(self):
        with lock_job(self.source / "dashboard.lock"), self.assertRaises(ValueError):
            backup.create(self.source, self.copy)
        self.assertFalse(self.copy.exists())

    def test_existing_or_nested_target_rejected(self):
        for target in (self.source, self.source / "nested", self.root):
            with self.subTest(target=target), self.assertRaises(ValueError):
                backup.create(self.source, target)
        backup.create(self.source, self.copy)
        with self.assertRaises(ValueError):
            backup.restore(self.copy, self.source)
        with self.assertRaises(ValueError):
            backup.restore(self.copy, self.copy / "nested")
        self.assertEqual(backup.verify(self.copy)["jobs"], 0)

    def test_missing_or_extra_files_and_tampering_rejected(self):
        backup.create(self.source, self.copy)
        db = self.copy / "data/control.sqlite3"
        misplaced = db.with_suffix(".lost")
        db.rename(misplaced)
        with self.assertRaises(ValueError):
            backup.restore(self.copy, self.target)
        misplaced.rename(db)
        db.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            backup.restore(self.copy, self.target)
        self.assertFalse(self.target.exists())

    def test_manifest_is_never_used_as_a_copy_path(self):
        backup.create(self.source, self.copy)
        path = self.copy / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["files"]["../outside"] = "invalid"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ValueError):
            backup.restore(self.copy, self.target)
        manifest["format"] = 99
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "格式"):
            backup.verify(self.copy)
        self.assertFalse((self.root / "outside").exists())

    def test_linked_files_rejected(self):
        try:
            (self.source / "link").symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"无法创建测试链接：{error}")
        with self.assertRaisesRegex(ValueError, "链接"):
            backup.create(self.source, self.copy)
        self.assertFalse(self.copy.exists())

    def test_incompatible_schema_or_broken_reference_rejected(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("INSERT INTO plan_drafts VALUES ('d','missing',1,'{}',0)")
            db.commit()
            with self.assertRaisesRegex(ValueError, "关联"):
                backup.create(self.source, self.copy)
            db.execute("INSERT INTO projects(id,cwd,path_key) VALUES ('missing','test','test')")
            db.execute("ALTER TABLE jobs ADD COLUMN future TEXT")
            db.commit()
            with self.assertRaisesRegex(ValueError, "不兼容"):
                backup.create(self.source, self.copy)
        self.assertFalse(self.copy.exists())

    def test_external_changes_during_copy_are_not_published(self):
        planner = self.source / "planner.local.json"
        planner.write_text("{}", encoding="utf-8")
        copy = backup.copy_file

        def edit_config(*args):
            copy(*args)
            planner.write_text('{"model":"changed"}', encoding="utf-8")

        def edit_database(*args):
            copy(*args)
            self.store.create(self.job, 4)

        for edit in (edit_config, edit_database):
            with self.subTest(edit=edit.__name__), patch("dashboard.backup.copy_file", side_effect=edit):
                with self.assertRaises(ValueError):
                    backup.create(self.source, self.copy)
                self.assertFalse(self.copy.exists())

    def test_copy_failure_does_not_publish_partial_restore(self):
        backup.create(self.source, self.copy)
        with patch("dashboard.backup.shutil.copyfile", side_effect=OSError("disk full")), self.assertRaises(OSError):
            backup.restore(self.copy, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(backup.verify(self.copy)["files"], 1)
