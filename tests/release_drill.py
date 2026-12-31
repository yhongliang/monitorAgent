"""Run explicitly with a full Git checkout. Only temporary, synthetic data is used."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASE = "4def723652290afebefdfc7059265bee6045f246"
MODULES = ("dashboard/__init__.py", "dashboard/models.py", "dashboard/store.py",
           "monitor.py", "app_server.py", "relay.py", "relay_memory.py", "reviewer.py")

# Run the same fixture with the two versions' own imports and SQLite initialization.
FIXTURE = """
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from dashboard.models import JobInput
from dashboard.store import Store
from monitor import State

directory, operation = Path(sys.argv[1]), sys.argv[2]
store = Store(directory)
store.initialize()
job = JobInput(title="跨版本验证", cwd=str(directory.parent), prompt="模拟验收", antigravity=True,
               routing_type="tests", max_relays=2, resume_until_complete=True)
if operation == "seed":
    key = store.create(job, 1, start=True)["id"]
    _, config = store.claim(2)
    path = directory / "jobs" / (key + ".local.json")
    path.parent.mkdir()
    path.write_text(json.dumps(config), encoding="utf-8")
    checkpoint = path.parent / ".monitor-state" / (path.name + ".json")
    checkpoint.parent.mkdir()
    State(checkpoint, config).save(dispatch={"previous_turn": None}, relay_count=1)
    store.finish(key, 3, "attention", "模拟派发待核对")
if operation == "upgrade":
    store.create(job, 4)
path, = (directory / "jobs").glob("*.local.json")
config = json.loads(path.read_text(encoding="utf-8"))
state = State(path.parent / ".monitor-state" / (path.name + ".json"), config)
key = path.name.split(".")[0]
print(json.dumps({"jobs": store.list_jobs(), "events": store.events(key, 10), "state": state.data}))
"""


class ReleaseDrill(unittest.TestCase):
    def run_fixture(self, cwd, *args):
        return subprocess.check_output([sys.executable, "-I", "-c", FIXTURE, *args], cwd=cwd, encoding="utf-8")

    def snapshot(self, action, *paths):
        output = subprocess.check_output([sys.executable, "-m", "dashboard.backup", action, *paths],
                                         cwd=ROOT, encoding="utf-8")
        return json.loads(output.splitlines()[0])

    def test_previous_release_round_trip(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            previous = root / "old"
            for module in MODULES:
                path = previous / module
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(subprocess.check_output(
                    ["git", "--no-replace-objects", "show", f"{BASE}:{module}"], cwd=ROOT))

            original, archive = root / "原数据", root / "升级前备份"
            upgraded, rollback = root / "升级副本", root / "回退副本"
            baseline = json.loads(self.run_fixture(previous, original, "seed"))
            self.assertEqual(baseline["state"]["dispatch"], {"previous_turn": None})
            self.assertEqual(baseline["jobs"][0]["monitor_state"], "attention")
            summary = self.snapshot("create", original, archive)
            self.assertEqual(summary["jobs"], 1)
            self.assertEqual(self.snapshot("verify", archive), summary)
            self.assertEqual(self.snapshot("restore", archive, upgraded), summary)
            self.assertEqual(json.loads(self.run_fixture(ROOT, upgraded, "read")), baseline)
            after = json.loads(self.run_fixture(ROOT, upgraded, "upgrade"))
            self.assertEqual(len(after["jobs"]), 2)
            self.assertEqual(after["state"], baseline["state"])
            self.assertEqual(self.snapshot("restore", archive, rollback), summary)
            for directory in (original, rollback):
                self.assertEqual(json.loads(self.run_fixture(previous, directory, "read")), baseline)
            self.assertEqual(json.loads(self.run_fixture(ROOT, upgraded, "read")), after)
            self.assertEqual(self.snapshot("verify", archive), summary)


if __name__ == "__main__":
    unittest.main()
