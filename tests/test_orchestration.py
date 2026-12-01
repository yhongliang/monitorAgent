from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from dashboard.api import create_app
from dashboard.models import next_window, Schedule
from dashboard.plan_runs import verify_documents
from dashboard.plans import discover_threads
from dashboard.scheduler import Scheduler
from dashboard.store import Store
from monitor import RunControl


class OrchestrationTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "first" / "app"
        self.other = self.root / "second" / "app"
        for project in (self.project, self.other):
            project.mkdir(parents=True)
        self.requirements = self.project / "requirements.md"
        self.requirements.write_bytes(b"# Requirements\r\nFrozen text\r\nAnother line\r\n")
        self.thread = {"id": "local-thread", "name": "Session", "status": "notLoaded"}
        self.reader = Mock(return_value={self.project: {self.thread["id"]: self.thread},
                                         self.other: {"other-thread": self.thread | {"id": "other-thread"}}})
        self.state = self.root / "state"

    def client(self):
        return TestClient(create_app(self.state, start_scheduler=False, thread_reader=self.reader),
                          base_url="http://localhost")

    def project_route(self, client):
        response = client.post("/api/orchestration/discover", json={})
        self.assertEqual(response.status_code, 200, response.text)
        entry = next(item for item in response.json() if item["cwd"] == str(self.project))
        return "/api/orchestration/projects/" + entry["id"]

    def reference(self, client, route):
        doc = client.get(route + "/document", params={"path": "requirements.md"}).json()
        return {"id": "requirements", "path": doc["path"], "sha256": doc["sha256"],
                "first_line": 2, "last_line": 2}

    def test_draft_survives_restart_with_frozen_document_and_no_jobs(self):
        with self.client() as client:
            route = self.project_route(client)
            reference = self.reference(client, route)
            payload = {"request": "Fix and verify", "thread_id": "local-thread", "documents": [reference],
                       "new_document": {"path": "new.md", "content": "  unchanged indentation\n"},
                       "items": [{"id": "fix", "title": "Fix", "mode": "execute", "requirement": "Fix it",
                                  "acceptance": "Tests passed", "document_ids": ["requirements"]},
                                 {"id": "verify", "title": "Follow the old session", "mode": "observe",
                                  "thread_id": "local-thread", "depends_on": ["fix"]}]}
            created = client.post(route + "/drafts", json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            draft = created.json()
            self.assertEqual(draft["documents"][0]["excerpt"], "Frozen text")
            self.assertEqual(draft["new_document"]["content"], "  unchanged indentation\n")
            self.assertFalse((self.project / "new.md").exists())
            self.assertEqual(client.get("/api/jobs").json(), [])
        self.requirements.write_text("# Replaced\nCurrent text", encoding="utf-8")
        with self.client() as client:
            self.assertEqual(client.get(route + "/drafts").json(), [draft])
            draft_route = route + "/drafts/" + draft["id"]
            self.assertEqual(client.get(draft_route + "/documents").json(), {"requirements": "changed"})
            updated = client.put(draft_route, json=payload | {"version": 1, "request": "Revised"})
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["documents"][0]["excerpt"], "Frozen text")
            self.assertEqual(client.put(draft_route, json=payload | {"version": 1}).status_code, 409)
            self.assertEqual(client.post(route + "/drafts", json=payload).status_code, 409)

    def test_rejects_project_mismatch_escaping_paths_and_forward_dependencies(self):
        with self.client() as client:
            route = self.project_route(client)
            projects = client.get("/api/orchestration/projects").json()
            self.assertEqual([project["name"] for project in projects], ["app", "app"])
            registered = client.post("/api/orchestration/projects", json={"cwd": str(self.project)})
            self.assertTrue(route.endswith(registered.json()["id"]))
            self.assertEqual(client.post(route + "/drafts", json={"thread_id": "other-thread"}).status_code, 422)
            self.assertEqual(client.get(route + "/document", params={"path": "../outside.md"}).status_code, 422)
            outside = self.root / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            with patch("dashboard.plans.Path.resolve", autospec=True) as resolve:
                resolve.side_effect = lambda path, **kwargs: outside if path.name == "alias.md" else path
                self.assertEqual(client.get(route + "/document", params={"path": "alias.md"}).status_code, 422)
            execute = {"mode": "execute", "requirement": "Do it", "acceptance": "Passing tests"}
            inputs = {"items": [execute | {"id": "first", "title": "First", "depends_on": ["second"]},
                                execute | {"id": "second", "title": "Second"}]}
            self.assertEqual(client.post(route + "/drafts", json=inputs).status_code, 422)

    def test_generation_maps_session_and_sends_only_scoped_context(self):
        config = {"MONITOR_PLANNER_URL": "https://example.com/v1/chat/completions",
                  "MONITOR_PLANNER_MODEL": "fixture", "MONITOR_PLANNER_API_KEY": "test-secret-value"}
        suggestion = {"items": [{"id": "watch", "title": "Watch", "mode": "observe", "thread_id": "s1",
                                 "document_ids": ["requirements"]}]}

        def response_for(suggested):
            return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(suggested)}}]}).encode())

        with self.client() as client, patch.dict("os.environ", config), patch(
                "dashboard.planner.urllib.request.build_opener") as opener:
            route = self.project_route(client)
            open_url = opener.return_value.open
            open_url.return_value = response_for(suggestion)
            payload = {"thread_id": "local-thread", "documents": [self.reference(client, route)],
                       "request": f"Check {self.project}"}
            result = client.post(route + "/generate", json=payload)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["items"][0]["thread_id"], "local-thread")
            prompt = json.loads(json.loads(open_url.call_args.args[0].data)["messages"][1]["content"])
            self.assertEqual(prompt["request"], "Check [项目目录]")
            self.assertEqual(prompt["documents"], [{"id": "requirements", "excerpt": "Frozen text"}])
            self.assertEqual(prompt["session"], {"id": "s1", "status": "notLoaded"})
            suggestion["items"][0]["document_ids"] = ["invented"]
            open_url.return_value = response_for(suggestion)
            self.assertEqual(client.post(route + "/generate", json=payload).status_code, 502)
            self.assertEqual(client.get(route + "/drafts").json(), [])
            self.assertEqual(client.get("/api/jobs").json(), [])

    def test_local_planner_file_takes_priority_and_is_reloaded(self):
        env = {"MONITOR_PLANNER_URL": "https://old.example.com/chat/completions",
               "MONITOR_PLANNER_MODEL": "old-model", "MONITOR_PLANNER_API_KEY": "old-test-secret",
               "MONITOR_PLANNER_API_KEY_ENV": "MONITOR_PLANNER_API_KEY"}
        settings = {"url": "https://local.example.com/v1/chat/completions",
                    "model": "local-model", "api_key": "local-test-secret"}
        path = self.state / "planner.local.json"
        with self.client() as client, patch.dict("os.environ", env), patch(
                "dashboard.planner.urllib.request.build_opener") as opener:
            route = self.project_route(client)
            path.write_text(json.dumps(settings), encoding="utf-8-sig")
            self.assertEqual(client.get("/api/orchestration/planner").json(), {"available": True, "issue": None})
            call = opener.return_value.open
            call.side_effect = lambda *_args, **_kwargs: BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
            for model in ("local-model", "updated-model"):
                path.write_text(json.dumps(settings | {"model": model}), encoding="utf-8-sig")
                result = client.post(route + "/generate", json={"request": "Build a local draft"})
                self.assertEqual(result.status_code, 200, result.text)
                sent = call.call_args.args[0]
                self.assertEqual(sent.full_url, settings["url"])
                self.assertEqual(sent.get_header("Authorization"), "Bearer local-test-secret")
                self.assertEqual(json.loads(sent.data)["model"], model)
                self.assertNotIn(settings["api_key"], result.text)
            blocked = client.post(route + "/generate", json={"request": settings["api_key"]})
            self.assertEqual(blocked.status_code, 422)
            self.assertNotIn(settings["api_key"], blocked.text)
            self.assertEqual(call.call_count, 2)
            path.write_text(json.dumps(settings | {"url": "http://insecure.example.com/chat/completions"}), encoding="utf-8")
            self.assertFalse(client.get("/api/orchestration/planner").json()["available"])
            self.assertEqual(client.post(route + "/generate", json={"request": "Draft"}).status_code, 503)
            self.assertEqual(call.call_count, 2)
            path.write_text(json.dumps(dict.fromkeys(settings, "")), encoding="utf-8")
            self.assertEqual(client.post(route + "/generate", json={"request": "Draft"}).status_code, 200)
            self.assertEqual(call.call_args.args[0].full_url, env["MONITOR_PLANNER_URL"])

    def test_discovery_pages_only_through_read_only_list_calls(self):
        with patch("dashboard.plans.AppServer") as server:
            call = server.return_value.__enter__.return_value.call
            call.side_effect = [{"data": [{"id": "a", "cwd": str(self.project)}], "nextCursor": "next"},
                                {"data": [{"id": "b", "cwd": str(self.other)}], "nextCursor": None}]
            result = discover_threads("codex")
            self.assertEqual(set(result), {self.project, self.other})
            self.assertEqual([entry.args[0] for entry in call.call_args_list], ["thread/list", "thread/list"])
            self.assertTrue(call.call_args.args[1]["currentAccountOnly"])
            self.assertEqual(call.call_args.args[1]["cursor"], "next")

    def submit_plan(self, client, route, items, **draft):
        saved_request = client.post(route + "/drafts", json={"items": items} | draft)
        self.assertEqual(saved_request.status_code, 201, saved_request.text)
        saved = saved_request.json()
        draft_route = route + "/drafts/" + saved["id"]
        response = client.post(draft_route + "/runs", json={"version": saved["version"]})
        self.assertEqual(response.status_code, 200, response.text)
        return draft_route, response.json()

    def test_submission_is_idempotent_and_dependencies_require_acceptance(self):
        execution = {"mode": "execute", "requirement": "Finish the change", "acceptance": "Tests pass"}
        items = [execution | {"id": "first", "title": "First"},
                 execution | {"id": "second", "title": "Second", "depends_on": ["first"]}]
        with self.client() as client:
            route = self.project_route(client)
            draft, run = self.submit_plan(client, route, items)
            repeated = client.post(draft + "/runs", json={"version": 1}).json()
            self.assertEqual(repeated, run)
            self.assertEqual(len(client.get("/api/jobs").json()), 2)
            first, second = [item["job_id"] for item in run["items"]]
            accept = route + f"/runs/{run['id']}/items/first/acceptance"
            evidence = {"result": "passed", "evidence": "The selected tests pass"}
            self.assertEqual(client.post(accept, json=evidence).status_code, 409)
            store = Store(self.state)
            self.assertEqual(store.claim(time.time())[0], first)
            store.finish(first, time.time(), "completed", "Codex finished")
            self.assertIsNone(store.claim(time.time()))
            failed = client.post(accept, json=evidence | {"result": "failed"})
            self.assertEqual(failed.json()["items"][1]["blocking_items"], ["first"])
            self.assertIsNone(store.claim(time.time()))
        with self.client() as client:
            self.assertEqual(client.get(draft + "/runs").json()[0]["items"][0]["acceptance_result"], "failed")
            approved = client.post(accept, json=evidence)
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["items"][1]["blocking_items"], [])
            self.assertEqual(store.claim(time.time())[0], second)
            self.assertEqual(client.post(accept, json={"result": "failed", "evidence": "Change mind"}).status_code, 409)

    def test_modified_document_blocks_dispatch_and_frozen_reference_is_explicit(self):
        with self.client() as client:
            route = self.project_route(client)
            ref = self.reference(client, route)
            items = [{"id": "fix", "title": "Fix", "mode": "execute", "requirement": "Read requirements",
                      "acceptance": "Test the work", "document_ids": [ref["id"]]}]
            draft, run = self.submit_plan(client, route, items, documents=[ref])
            self.requirements.write_text("New text", encoding="utf-8")
            store = Store(self.state)
            job, config = store.claim(time.time())
            launched = []

            def runner(_exe, path, control):
                control.before_dispatch()
                launched.append(json.loads(path.read_text(encoding="utf-8"))["prompt"])
                return 0

            control = RunControl(Mock(), before_dispatch=lambda: verify_documents(store, job, config["cwd"]))
            scheduler = Scheduler(store, "codex", runner=runner)
            scheduler.run(job, config, control)
            self.assertEqual(launched, [])
            current = client.get(draft + "/runs").json()[0]["items"][0]
            self.assertEqual(current["monitor_state"], "attention")
            self.assertEqual(current["document_issues"], [{"path": "requirements.md", "reason": "changed"}])
            self.assertEqual(client.post(f"/api/jobs/{job}/actions/start", json={}).status_code, 409)
            resume = client.post(route + f"/runs/{run['id']}/items/fix/documents", json={"use_frozen": True})
            self.assertEqual(resume.status_code, 200, resume.text)
            self.assertEqual(store.claim(time.time())[0], job)
            scheduler.run(job, config, control)
            self.assertIn("Frozen text", launched[0])
            self.assertNotIn("New text", launched[0])

    def test_scheduled_submission_waits_for_window(self):
        with self.client() as client:
            route = self.project_route(client)
            schedule = Schedule(mode="once", at="2099-04-01T01:00")
            items = [{"id": "execute", "title": "Run in window", "mode": "execute", "requirement": "Do work",
                      "acceptance": "Provide result", "max_resumes": 1}]
            _, run = self.submit_plan(client, route, items, schedule=schedule.model_dump())
            job = run["items"][0]["job_id"]
            self.assertEqual(run["items"][0]["monitor_state"], "scheduled")
            self.assertEqual(client.post(f"/api/jobs/{job}/actions/start", json={}).status_code, 409)
            store = Store(self.state)
            start, _ = next_window(schedule, time.time())
            store.advance(start - 1)
            self.assertIsNone(store.claim(start - 1))
            store.advance(start)
            claimed, config = store.claim(start)
            self.assertEqual((claimed, config["max_resumes"]), (job, 1))

    def test_existing_session_snapshot_never_creates_a_job_or_turn(self):
        with self.client() as client, patch("dashboard.plan_runs.AppServer") as server:
            route = self.project_route(client)
            _, run = self.submit_plan(client, route, [{"id": "observe", "title": "Observe", "mode": "observe",
                                                        "thread_id": "local-thread"}])
            call = server.return_value.__enter__.return_value.call
            call.side_effect = [{"thread": {"id": "local-thread", "cwd": str(self.project), "status": {"type": "idle"}}},
                                {"data": [{"id": "viewed", "status": "completed"}]}]
            observed = client.post(route + f"/runs/{run['id']}/items/observe/observe", json={})
            self.assertEqual(observed.status_code, 200, observed.text)
            self.assertEqual(observed.json()["items"][0]["observation"]["turn_id"], "viewed")
            self.assertEqual([entry.args[0] for entry in call.call_args_list], ["thread/read", "thread/turns/list"])
            self.assertEqual(client.get("/api/jobs").json(), [])

    def test_stage_check_evidence_and_markdown_gate_downstream(self):
        basic = {"mode": "execute", "requirement": "Implement change", "acceptance": "- Run the fixtures\n- Check the visible output"}
        with self.client() as client:
            route = self.project_route(client)
            store = Store(self.state)
            scheduler = Scheduler(store, "codex", runner=lambda *_args: 0)
            for code in (2, 0):
                with self.subTest(exit_code=code):
                    items = [basic | {"id": "first", "title": "First", "checks": [["python", "-c", f"raise SystemExit({code})"]]},
                             basic | {"id": "second", "title": "Second", "depends_on": ["first"]}]
                    draft, run = self.submit_plan(client, route, items, continuous=True)
                    first, config = store.claim(time.time())
                    self.assertTrue(config["resume_until_complete"])
                    scheduler.run(first, config, RunControl(Mock()))
                    first_row, second_row = client.get(draft + "/runs").json()[0]["items"]
                    self.assertEqual(first_row["verification_result"], "failed" if code else "passed")
                    self.assertEqual(second_row["blocking_items"], ["first"] if code else [])
                    self.assertTrue((self.project / first_row["report_path"]).is_file())
                    report = client.get(route + f"/runs/{run['id']}/items/first/report")
                    self.assertEqual(report.status_code, 200, report.text)
                    self.assertIn("- [ ] Check the visible output", report.text)
                    self.assertIn(f"退出码 {code}", report.text)
                    claimed = store.claim(time.time())
                    if code:
                        self.assertIsNone(claimed)
                    else:
                        self.assertEqual(claimed[0], second_row["job_id"])
                        scheduler.run(*claimed, RunControl(Mock()))
                        final = client.get(draft + "/runs").json()[0]["items"][1]
                        self.assertEqual(final["verification_result"], "manual")
                        self.assertIsNone(final["acceptance_result"])
