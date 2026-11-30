import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from taskboard.client import register, schedule
from taskboard.codex_activity import active_agents
from taskboard.codex_usage import ULTRAFAST_LIST_PRICE_START, Rollout, UsageMeter, api_nanos, session_fingerprint
from taskboard.quota_sync import quota_windows, recent_quota_receipt
from taskboard.server import Board, Handler
from taskboard.worker import expand_zip


class TaskBoardTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, {
            "TASKBOARD_DATA": directory.name,
            "TASKBOARD_SECRET": "local-taskboard-test-secret-012345",
            "TASKBOARD_RELAY_ADMIN": "test-token",
            "TASKBOARD_TARGET": "test-node",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.board = Board()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = server.server_port
        server.board = self.board
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.owner = self.board.token("owner")
        self.invite = self.board.token("invite")

    def request(self, path, token="", body=None, status=200, raw=False):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=4)
        headers = {"Authorization": f"Bearer {token}"}
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            destination = path if path.startswith("/") else "/tasks/api/" + path
            conn.request("GET" if body is None else "POST", destination, body, headers)
            response = conn.getresponse()
            content = response.read()
            self.assertEqual(response.status, status, content)
            return content if raw else json.loads(content)
        finally:
            conn.close()

    def file(self, token, name, content):
        return self.request("uploads?name=" + name, token, content, status=201)["id"]

    def test_uploads_share_one_storage_budget(self):
        with patch("taskboard.server.MAX_STORAGE", 8):
            self.file(self.invite, "first.zip", b"12345")
            self.request("uploads?name=second.zip", self.board.token("agent"), b"6789", status=507)
            self.file(self.owner, "last.txt", b"678")

    def test_unlisted_task_retains_history_and_leaves_all_lists(self):
        agent = self.board.token("agent")
        ident = self.request("tasks", agent, {"title": "Archive", "body": "Archive"}, status=201)["id"]
        route = "tasks/" + ident + "/listing"
        original = self.request("progress/" + ident)
        self.request(route, agent, {"listed": False}, status=403)
        self.request(route, self.owner, {"listed": "false"}, status=400)
        for listed in (False, False, True):
            self.assertEqual(self.request(route, self.owner, {"listed": listed}), {"listed": listed})
            for path, token in (("dashboard", ""), ("scheduler", agent), ("tasks", self.owner)):
                self.assertEqual(ident in {t["id"] for t in self.request(path, token)["tasks"]}, listed)
            self.assertEqual(self.request("progress/" + ident), original)

    def test_quota_windows_keep_latest_account_sample(self):
        sample = {"sampled": int(time.time()) - 2, "windows": quota_windows({"rateLimitsByLimitId": {
            "codex": {"primary": {"windowDurationMins": 10080, "usedPercent": 19, "resetsAt": None},
                      "secondary": None}}})}
        agent = self.board.token("agent")
        self.request("quota/usage", self.invite, sample, status=403)
        self.request("quota/usage", agent, sample)
        self.request("quota/usage", agent, {"sampled": sample["sampled"] - 1, "windows": [
            {"minutes": 10080, "used": 100, "reset": None}]})
        self.request("quota/usage", agent, {"sampled": sample["sampled"], "windows": []}, status=400)
        self.assertEqual(self.request("dashboard")["quota_usage"], sample)

    def test_quota_forecast_uses_samples_in_the_same_cycle(self):
        end = int(time.time()) - 5
        reset = end + 7200
        def send(offset, used, resets=reset):
            self.request("quota/usage", self.owner, {"sampled": end + offset,
                         "windows": [{"minutes": 10080, "used": used, "reset": resets}]})
            return self.request("dashboard")["quota_usage"]["windows"][0]
        send(-3600, 20)
        self.assertEqual(send(-1800, 30)["forecast"], "after_reset")
        self.assertEqual(send(-600, 60)["exhausts_at"], end - 600 + 3000)
        self.assertNotIn("forecast", send(-100, 8))
        self.assertNotIn("forecast", send(0, 1, reset + 604800))

    def test_public_speed_mix_and_cost_include_legacy_reporters(self):
        for name, splits, cost in (("new-node", {"standard": 1, "fast": 2}, 3_000_000_000),
                                   ("old-node", {}, 1_000_000_000)):
            ident = self.request("machines", self.owner, {"label": name, "worker_name": name}, status=201)["id"]
            token = self.request("machines/" + ident + "/telemetry", self.owner)["token"]
            model = {"model": "gpt-6.2-sol", "calls": 3}
            usage = {"since": 1700000000, "tokens": 900, "calls": 3, "api_value_nanos": cost, "api_priced_tokens": 900,
                     "models": [model]}
            if splits:
                model["speeds"] = splits
                usage["api_speed_nanos"] = 1_000_000_000
            self.request("telemetry/" + name, token, {"codex_usage": usage})
        usage = self.request("dashboard")["codex_usage"]
        self.assertEqual(usage["top_models"][0]["speeds"], {"standard": 1, "fast": 2, "unknown": 3})
        self.assertEqual((usage["api_value_usd"], usage["api_speed_usd"]), (4.0, 1.0))

    def test_agent_registers_with_its_access_file_and_download_ticket(self):
        access_file = self.board.root / "access.html"
        token = self.board.token("agent")
        url = f"http://127.0.0.1:{self.port}/tasks"
        access_file.write_text(f'<meta name="taskboard-url" content="{url}">'
                               f'<meta name="taskboard-agent-token" content="{token}">', encoding="utf-8")
        attachment = self.board.root / "project.zip"
        attachment.write_bytes(b"agent attachment")
        args = SimpleNamespace(url=url, access_file=access_file, markdown="# Task", markdown_file=None,
                               github="", file=[attachment], title="Agent submission")
        with patch.dict(os.environ, {"TASKBOARD_AGENT_TOKEN": ""}):
            created = register(args)
        task = "tasks/" + created["id"]
        self.assertEqual(urlsplit(created["share_url"]).fragment, "")
        self.request("tasks", token, status=403)
        self.request(task + "/updates", token, {"body": "cannot edit"}, status=403)
        view = self.request("progress/" + created["id"])
        self.assertEqual(view["state"], "waiting")
        self.assertEqual(view["title"], "Agent submission")
        self.assertNotIn("body", view)
        self.assertNotIn("files", view)
        private = self.request(task, self.owner)
        path = task + "/files/" + private["files"][0]["id"]
        self.request(path, status=401)
        self.request(path + "/link", token, status=403)
        ticket = self.request(path + "/link", self.owner)["url"]
        self.assertEqual(self.request(ticket, raw=True), b"agent attachment")
        self.request(ticket + "0", status=401)

    def test_invite_upload_and_public_progress(self):
        self.request("tasks", status=401)
        self.request("tasks", self.invite, status=403)
        input_id = self.file(self.invite, "project.zip", b"package bytes")
        created = self.request("tasks", self.invite, {"files": [input_id]}, status=201)
        task = "tasks/" + created["id"]
        progress = "progress/" + created["id"]
        initial = self.request(task, self.owner)
        self.assertEqual(initial["title"], "project.zip")
        self.assertEqual(self.request(progress)["title"], "任务进度")
        self.assertEqual(self.request(task + "/files/" + input_id, self.owner, raw=True), b"package bytes")
        self.request(task + "/updates", body={"body": "blocked"}, status=401)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.request, task + "?after=" + str(initial["version"]), self.owner)
            self.request(task + "/updates", self.owner, {"state": "working", "body": "**building**"}, status=201)
            self.assertEqual(future.result(timeout=4)["updates"][0]["body"], "**building**")
        self.assertEqual(self.request(progress)["updates"][0]["body"], "**building**")
        self.request("tasks", self.invite, {"files": [input_id]}, status=400)
        self.assertEqual(len(self.request("tasks", self.owner)["tasks"]), 1)
        self.request(task + "/updates", self.owner, {"kind": "delivery", "body": "blocked"}, status=400)
        self.request(task + "/updates", self.owner, {"state": "completed"}, status=201)
        self.assertEqual(self.request(progress)["state"], "completed")

    def test_url_only_and_run_scoped_staging(self):
        one = self.request("tasks", self.invite, {"github": "https://github.com/example/demo/issues/2"}, status=201)
        task = "tasks/" + one["id"]
        self.assertNotIn("github", self.request("progress/" + one["id"]))
        self.request(task + "/runs", self.owner, {"command": "echo test"}, status=409)
        upload = self.file(self.owner, "sources.zip", b"repo snapshot")
        self.request(task + "/inputs", self.owner, {"files": [upload]}, status=201)
        second = self.request("machines", self.owner, {"label": "Build server", "worker_name": "second-node"},
                              status=201)["id"]
        agent = self.board.token("agent")
        self.request(task + "/machine", agent, {"machine_id": second})

        def relay(path, data=None):
            if path == "/api/workers":
                return {"workers": [{"id": "default-id", "name": "test-node", "online": True,
                                     "caps": {"taskboard_runner": 1}, "current_job": None},
                                    {"id": "second-id", "name": "second-node", "online": True,
                                     "caps": {"taskboard_runner": 1}, "current_job": None}]}
            self.assertEqual(path, "/api/jobs")
            self.assertEqual(data["target"], "second-id")
            self.assertFalse(data["shell"])
            self.worker_token = data["env"]["TASKBOARD_RUN_TOKEN"]
            return {"job_id": "fake-relay"}

        with patch.object(self.board, "relay", side_effect=relay):
            run = self.request(task + "/runs", self.owner, {"command": "echo test"}, status=201)
        self.request(task + "/machine", agent, {"machine_id": None}, status=409)
        run_path = "runs/" + run["id"]
        self.request(run_path, self.owner, status=401)
        manifest = self.request(run_path, self.worker_token)
        self.assertEqual(manifest["files"][0]["id"], upload)
        self.assertEqual(self.request(run_path + "/files/" + upload, self.worker_token, raw=True), b"repo snapshot")
        self.request(run_path + "/files?name=result.txt", self.worker_token, b"result", status=404)
        self.assertNotIn("runs", self.request("progress/" + one["id"]))
        staged = self.file(self.owner, "legacy-output.txt", b"legacy bytes")
        with self.board.db() as db:
            event = db.execute("""INSERT INTO updates(task_id,kind,state,body,created)
                                  VALUES (?, 'delivery', 'delivered', 'legacy text', 0)""", (one["id"],)).lastrowid
            db.execute("UPDATE files SET task_id=?,update_id=? WHERE id=?", (one["id"], event, staged))
            db.execute("UPDATE tasks SET state='delivered',note='legacy text' WHERE id=?", (one["id"],))
        self.assertEqual(self.request("progress/" + one["id"])["updates"], [])
        self.assertEqual(Board().detail(one["id"])["state"], "completed")
        self.assertEqual(self.request("tasks", self.owner)["tasks"][0]["note"], "")
        self.request(task + "/files/" + staged, self.owner, status=404)
        self.request(task + "/files/" + staged + "/link", self.owner, status=404)

    def test_public_dashboard_metrics_and_scheduling_permissions(self):
        for route in ("/tasks/all", "/tasks/manage/all"):
            self.assertIn(b"/tasks/board.js", self.request(route, raw=True))
        self.request("scheduler", status=401)
        agent = self.board.token("agent")
        source = self.request("tasks", self.invite, {"body": "private task body"}, status=201)["id"]
        entry = {"label": "Public build node", "worker_name": "private-node-1"}
        self.request("machines", agent, entry, status=403)
        machine = self.request("machines", self.owner, entry, status=201)["id"]
        self.request("scheduler", self.invite, status=403)
        telemetry = self.request("machines/" + machine + "/telemetry", self.owner)["token"]
        self.request("machines/" + machine + "/telemetry", agent, status=403)
        self.request("telemetry/private-node-1", agent, {"cpu": 5}, status=401)
        self.request("telemetry/private-node-1", telemetry, {"cpu": 12, "memory": 31, "disk": 65})
        self.request("tasks/" + source + "/machine", agent, {"machine_id": machine})
        self.request("tasks/" + source + "/estimate", agent, {"estimate": 105}, status=400)
        self.request("tasks/" + source + "/estimate", agent, {"estimate": 28}, status=201)
        self.request("agents/heartbeat", agent, {"agent": "session-a"})
        self.request("agents/heartbeat", agent, {"agent": "session-a"})
        public = self.request("dashboard")
        self.assertEqual(public["working_agents"], 1)
        signals = next(item for item in public["machines"] if item["label"] == entry["label"])
        self.assertEqual(signals["cpu"], 12)
        self.assertNotIn("worker_name", signals)
        task = public["tasks"][0]
        self.assertEqual(task["estimate"], 28)
        self.assertEqual(task["title"], "任务进度")
        self.assertNotIn("machine_id", task)
        self.assertEqual(self.request("scheduler", agent)["tasks"][0]["machine_id"], machine)
        self.request("agents/heartbeat", agent, {"agent": "session-a", "active": False})
        self.assertEqual(self.request("dashboard")["working_agents"], 0)

    def test_steps_and_public_title_are_separate_from_intake(self):
        ident = self.request("tasks", self.invite, {"body": "Private package description"}, status=201)["id"]
        agent = self.board.token("agent")
        path = "tasks/" + ident + "/plan"
        steps = [{"label": "Build sources", "state": "done"}, {"label": "Review warnings", "state": "active"}]
        self.request(path, agent, {"revision": 0, "public_title": "Title"}, status=403)
        self.request(path, self.invite, {"revision": 0, "steps": steps}, status=403)
        self.request(path, self.owner, {"revision": 0, "public_title": "Public project"})
        self.request(path, agent, {"revision": 1, "steps": steps})
        self.request(path, agent, {"revision": 1, "steps": []}, status=409)
        self.request(path, agent, {"revision": 2, "steps": [{"label": "", "state": "done"}]}, status=400)
        progress = self.request("progress/" + ident)
        self.assertEqual(progress["title"], "Public project")
        self.assertEqual(progress["steps"], steps)
        self.assertEqual(progress["plan_revision"], 2)
        self.assertNotIn("body", progress)
        card = self.request("dashboard")["tasks"][0]
        self.assertEqual(card["step"], steps[1])
        self.assertEqual((card["steps_done"], card["steps_total"]), (1, 2))

    def test_owner_edits_task_content_with_revision_and_preserves_task_links(self):
        file_id = self.file(self.invite, "input.zip", b"task input")
        ident = self.request("tasks", self.invite, {"title": "Initial name", "body": "Initial Markdown",
                                                   "files": [file_id]}, status=201)["id"]
        task = "tasks/" + ident
        original = self.request(task, self.owner)
        agent = self.board.token("agent")
        steps = [{"label": "Review", "state": "active"}]
        self.request(task + "/plan", agent, {"revision": 0, "steps": steps})
        machine = self.request("scheduler", agent)["machines"][0]["id"]
        self.request(task + "/machine", agent, {"machine_id": machine})
        self.request(task + "/updates", self.owner,
                     {"state": "working", "body": "Public status", "estimate": 35}, status=201)
        before_edit = self.request(task, self.owner)
        self.assertEqual(before_edit["content_revision"], original["content_revision"])
        edit = {"revision": original["content_revision"], "title": "Private name", "public_title": "Public name",
                "body": "# Revised Markdown\n\nPrivate text", "github": "https://github.com/example/demo/issues/7"}
        self.request(task + "/edit", body=edit, status=401)
        for role in (agent, self.invite):
            self.request(task + "/edit", role, edit, status=403)
        self.request(task + "/edit", self.owner, {**edit, "github": "https://example.com/issue"}, status=400)
        self.request(task + "/edit", self.owner, {"revision": edit["revision"], "title": "Incomplete"}, status=400)
        saved = self.request(task + "/edit", self.owner, edit)
        for name in ("title", "public_title", "body", "github"):
            self.assertEqual(saved[name], edit[name])
        for name in ("id", "share_url", "files", "steps", "machine_id", "state", "estimate", "updates"):
            self.assertEqual(saved[name], before_edit[name])
        self.assertEqual(saved["version"], before_edit["version"] + 1)
        self.assertEqual(saved["plan_revision"], before_edit["plan_revision"] + 1)
        self.assertEqual(self.request(task + "/edit", self.owner, edit)["version"], saved["version"])
        self.request(task + "/edit", self.owner, {**edit, "body": "Stale draft"}, status=409)
        self.request(task + "/plan", agent, {"revision": before_edit["plan_revision"], "steps": []}, status=409)
        published = self.request("progress/" + ident)
        self.assertEqual(published["title"], "Public name")
        self.assertEqual(self.request("dashboard")["tasks"][0]["title"], "Public name")
        for name in ("body", "github", "content_revision", "files"):
            self.assertNotIn(name, published)
        attachment_only = self.request(task + "/edit", self.owner, {
            **edit, "revision": saved["content_revision"], "public_title": "", "body": "", "github": ""})
        self.assertEqual(attachment_only["files"], saved["files"])
        self.assertEqual(self.request("progress/" + ident)["title"], "任务进度")
        bare = self.request("tasks", self.invite, {"body": "Only input"}, status=201)["id"]
        detail = self.request("tasks/" + bare, self.owner)
        self.request("tasks/" + bare + "/edit", self.owner, {
            "revision": detail["content_revision"], "title": "Only title", "public_title": "",
            "body": "", "github": ""}, status=400)

    def test_status_only_device_shows_public_specs_and_cannot_run_jobs(self):
        created = self.request("machines", self.owner, {
            "label": "Main device", "worker_name": "my-desktop", "mode": "reporter",
        }, status=201)
        token = self.request("machines/" + created["id"] + "/telemetry", self.owner)["token"]
        specs = {"vcpu": 16, "ram_bytes": 32 * 2**30, "gpus": [{"name": "Example GPU", "vram_bytes": 16 * 2**30}]}
        self.request("telemetry/my-desktop", token, {"hardware": specs, "in_use": False, "cpu": 25})
        machine = next(node for node in self.request("dashboard")["machines"] if node["label"] == "Main device")
        self.assertEqual(machine["state"], "reporting")
        self.assertEqual(machine["hardware"], specs)
        self.assertIs(machine["in_use"], False)
        ident = self.request("tasks", self.invite, {"body": "Fixture"}, status=201)["id"]
        self.request("tasks/" + ident + "/machine", self.board.token("agent"), {"machine_id": created["id"]})
        self.request("tasks/" + ident + "/runs", self.owner, {"command": "echo task"}, status=409)

    def test_codex_aggregate_is_public_and_expires_with_device_sample(self):
        machine = self.request("machines", self.owner, {
            "label": "Codex device", "worker_name": "codex-desktop", "mode": "reporter",
        }, status=201)["id"]
        token = self.request("machines/" + machine + "/telemetry", self.owner)["token"]
        self.request("telemetry/codex-desktop", token, {"codex_active_subagents": True}, status=400)
        self.request("telemetry/codex-desktop", token, {"codex_active_main": 0, "codex_active_subagents": 0})
        self.assertEqual(self.request("dashboard")["codex_active_agents"], 0)
        self.request("telemetry/codex-desktop", token, {"codex_active_main": 2, "codex_active_subagents": 3})
        public = self.request("dashboard")
        device = next(item for item in public["machines"] if item["label"] == "Codex device")
        self.assertEqual(public["codex_active_subagents"], 3)
        self.assertEqual(public["codex_active_main"], 2)
        self.assertEqual(public["codex_active_agents"], 5)
        self.assertEqual(device["codex_active_subagents"], 3)
        self.assertNotIn("worker_name", device)
        with self.board.db() as db:
            db.execute("UPDATE machines SET sampled=0 WHERE id=?", (machine,))
        self.assertIsNone(self.request("dashboard")["codex_active_agents"])

    def test_existing_relay_desktop_keeps_specs_and_reports_job_activity(self):
        self.request("machines", self.owner, {
            "label": "Desktop", "worker_name": "registered-desktop",
            "hardware": {"vcpu": 20, "gpus": [{"name": "Example adapter", "vram_bytes": None}]},
        }, status=201)
        workers = [{"id": "record", "name": "registered-desktop", "online": True,
                    "current_job": "native-job", "caps": {}}]
        with patch.object(self.board, "relay", return_value={"workers": workers}):
            self.board.refresh_workers()
            device = next(node for node in self.request("dashboard")["machines"] if node["label"] == "Desktop")
            self.assertEqual(device["state"], "relay_busy")
            self.assertTrue(device["job_active"])
            self.assertEqual(device["hardware"]["vcpu"], 20)
            workers[0]["online"] = False
            device = next(node for node in self.request("dashboard")["machines"] if node["label"] == "Desktop")
            self.assertFalse(device["relay_online"])
            self.assertEqual(device["state"], "offline")
            self.assertEqual(device["hardware"]["gpus"][0]["name"], "Example adapter")

    def test_codex_usage_keeps_last_good_public_sample(self):
        machine = self.request("machines", self.owner, {
            "label": "Usage device", "worker_name": "usage-desktop", "mode": "reporter",
        }, status=201)["id"]
        token = self.request("machines/" + machine + "/telemetry", self.owner)["token"]
        route = "telemetry/usage-desktop"
        usage = {"since": 1700000000, "tokens": 2_345_678_901, "calls": 35, "top_model": "gpt-example", "tps": 4.75}
        self.assertIsNone(self.request("dashboard")["codex_usage"])
        self.request(route, token, {"codex_usage": {**usage, "tps": float("inf")}}, status=400)
        self.request(route, token, {"codex_usage": {**usage, "recent_peak": {"at": time.time(), "tps": -1}}}, status=400)
        self.request(route, token, {"codex_usage": {**usage, "calls": True}}, status=400)
        self.request(route, token, {"codex_usage": {**usage, "top_model": "<script>"}}, status=400)
        self.request(route, token, {"codex_usage": {**usage, "private": "discard"}})
        public = self.request("dashboard")["codex_usage"]
        self.assertTrue(public["live"])
        self.assertEqual(public["label"], "Usage device")
        self.assertEqual({key: public[key] for key in usage}, usage)
        self.assertNotIn("private", public)
        with self.board.db() as db:
            db.execute("UPDATE machines SET codex_usage_sampled=1 WHERE id=?", (machine,))
        self.request(route, token, {"codex_usage": None})
        stale = self.request("dashboard")["codex_usage"]
        self.assertFalse(stale["live"])
        self.assertEqual(stale["sampled"], 1)
        self.assertEqual(stale["tps"], 4.75)

    def test_codex_task_usage_matches_claim_time_and_deduplicates_retries(self):
        agent = self.board.token("agent")
        device = self.request("scheduler", agent)["machines"][0]
        token = self.request("machines/" + device["id"] + "/telemetry", self.owner)["token"]
        route = "telemetry/" + device["worker_name"]
        task_a, task_b = [self.request("tasks", agent, {"title": title, "body": title}, status=201)["id"]
                          for title in ("First", "Second")]
        chat_id = "12340000-0000-0000-0000-000000000001"
        chat = session_fingerprint(chat_id)
        other = "b" * 64
        access_file = self.board.root / "claim-access.html"
        url = f"http://127.0.0.1:{self.port}/tasks"
        access_file.write_text(f'<meta name="taskboard-url" content="{url}">'
                               f'<meta name="taskboard-agent-token" content="{agent}">', encoding="utf-8")
        fixture = SimpleNamespace(url=url, access_file=access_file, command="bind",
                                  task=task_a, machine=device["worker_name"])
        with patch.dict(os.environ, {"CODEX_THREAD_ID": chat_id.upper(), "TASKBOARD_AGENT_TOKEN": ""}):
            schedule(fixture)
            schedule(fixture)
        self.request("tasks/" + task_a + "/machine", agent, {"machine_id": device["id"], "codex_session": other})
        self.request("tasks/" + task_b + "/machine", agent, {"machine_id": device["id"], "codex_session": chat})
        self.request("tasks/" + task_b + "/machine", agent, {"machine_id": None, "codex_session": chat})
        with self.board.db() as db:
            claimed, switched, released = [row[0] for row in db.execute(
                "SELECT started FROM codex_claims WHERE session=? ORDER BY id", (chat,))]
            other_start = db.execute("SELECT started FROM codex_claims WHERE session=?", (other,)).fetchone()[0]
        between = (claimed + switched) / 2
        receipts = [["1" * 64, chat, claimed - 1, 900],
                    ["2" * 64, chat, between, 80], ["3" * 64, chat, between, 30],
                    ["4" * 64, other, other_start + 1, 40], ["5" * 64, chat, (switched + released) / 2, 20],
                    ["6" * 64, chat, released + 1, 1000]]
        self.request(route, token, {"codex_task_receipts": [["7"*64, "raw-uuid", between, 1]]}, status=400)
        for _ in range(2):
            self.assertTrue(self.request(route, token, {"codex_task_receipts": receipts})["task_receipts_accepted"])
        public = self.request("progress/" + task_a)["codex_usage"]
        self.assertEqual(public, {"tokens": 150, "calls": 3, "sessions": 2,
                                 "by_session": [{"tokens": 110, "calls": 2}, {"tokens": 40, "calls": 1}]})
        self.assertEqual(self.request("progress/" + task_b)["codex_usage"]["tokens"], 20)
        cards = {card["id"]: card for card in self.request("dashboard")["tasks"]}
        self.assertEqual(cards[task_a]["codex_usage"], {"tokens": 150, "calls": 3, "sessions": 2})
        self.assertEqual(self.request("tasks/" + task_a, self.owner)["codex_usage"], public)

    def test_codex_totals_add_every_reporter_and_ignore_replayed_snapshots(self):
        reports = []
        for n in range(2):
            name = f"codex-reporter-{n}"
            machine = self.request("machines", self.owner, {"label": name, "worker_name": name}, status=201)["id"]
            token = self.request("machines/" + machine + "/telemetry", self.owner)["token"]
            reports.append(("telemetry/" + name, token))
        sample = {"since": 1700000000, "tokens": 120, "calls": 2, "top_model": None, "tps": None,
                  "models": [{"model": "model-a", "calls": 1}, {"model": "model-b", "calls": 1}]}
        now = time.time()
        self.request(*reports[0], {"codex_usage": {**sample, "recent_peak": {"at": now, "tps": 9.0}}})
        self.request(*reports[1], {"codex_usage": {**sample, "tokens": 150, "calls": 5,
                     "recent_peak": {"at": now, "tps": 4.0},
                     "models": [{"model": "model-a", "calls": 2}, {"model": "model-b", "calls": 1},
                                {"model": "model-c", "calls": 1}, {"model": "model-d", "calls": 1}]}})
        self.request(*reports[0], {"codex_usage": {**sample, "models": sample["models"] * 2}}, status=400)
        self.request(*reports[0], {"codex_usage": {**sample, "calls": 1}}, status=400)
        self.request(*reports[0], {"codex_usage": {**sample, "tokens": 30, "calls": 1, "models": []}})
        self.request(*reports[1], {"cpu": 10})
        total = self.request("dashboard")["codex_usage"]
        self.assertEqual((total["tokens"], total["calls"], total["reporters"]), (270, 7, 2))
        self.assertEqual((total["peak_tps"], total["peak_window_seconds"]), (9.0, 60))
        self.request(*reports[0], {"codex_usage": {**sample, "recent_peak": {"at": now-61, "tps": 90.0}}})
        self.assertEqual(self.request("dashboard")["codex_usage"]["peak_tps"], 4.0)
        with self.board.db() as db:
            db.execute("UPDATE machines SET codex_usage_sampled=1 WHERE worker_name='codex-reporter-1'")
        self.assertIsNone(self.request("dashboard")["codex_usage"]["peak_tps"])
        self.assertEqual(total["top_models"], [{"model": "model-a", "percent": 42.857},
                                               {"model": "model-b", "percent": 28.571},
                                               {"model": "model-c", "percent": 14.286}])
        self.assertNotIn("models", total)
        self.request(*reports[0], {"codex_usage": {**sample, "since": 1700000100, "tokens": 0, "calls": 0, "models": []}})
        self.request(*reports[0], {"codex_usage": sample})
        total = self.request("dashboard")["codex_usage"]
        self.assertEqual((total["tokens"], total["calls"], total["since"]), (150, 5, 1700000000))

    def test_quota_status_api_permissions_and_client(self):
        agent = self.board.token("agent")
        invite = self.board.token("invite")
        initial = self.request("quota")
        self.assertEqual(initial["state"], "normal")
        self.assertEqual(initial["reset_cards"], 0)
        self.assertEqual(self.request("dashboard")["quota"], initial)

        # Unauthenticated and invite cannot mutate quota
        self.request("quota", None, {"state": "exhausted"}, status=401)
        self.request("quota", invite, {"state": "exhausted"}, status=403)
        # Invalid payloads rejected
        self.request("quota", agent, {}, status=400)
        self.request("quota", agent, {"state": "broken"}, status=400)
        self.request("quota", agent, {"reset_cards": -1}, status=400)
        self.request("quota", agent, {"subscription_expires_at": "2026-11-30 23:45:31"}, status=400)
        self.request("quota", agent, {"unknown_field": 1}, status=400)

        # External agent updates quota via API & CLI
        updated = self.request("quota", agent, {
            "state": "exhausted",
            "reset_cards": 1,
            "plan_tier": "Pro 20x",
            "subscription_expires_at": "2026-11-30T23:45:31+08:00",
        })
        self.assertEqual(updated["state"], "exhausted")
        self.assertEqual(updated["reset_cards"], 1)
        self.assertEqual(updated["plan_tier"], "Pro 20x")
        self.assertEqual(updated["subscription_expires_at"], 1796053531.0)
        self.assertEqual(self.request("dashboard")["quota"]["state"], "exhausted")
        self.assertEqual(self.request("scheduler", agent)["quota"]["plan_tier"], "Pro 20x")
        task_id = self.request("tasks", agent, {"title": "Quota check", "body": "Body"}, status=201)["id"]
        self.assertEqual(self.request("progress/" + task_id)["quota"]["reset_cards"], 1)

        # Partial update preserves other fields and client helper works
        url = f"http://127.0.0.1:{self.port}/tasks"
        with patch.dict(os.environ, {"TASKBOARD_AGENT_TOKEN": agent}):
            res = schedule(SimpleNamespace(url=url, access_file=Path("unused"), command="quota",
                                           state="normal", reset_cards=None, plan_tier=None,
                                           expires=None, clear_expires=False, message=None))
        self.assertEqual(res["state"], "normal")
        self.assertEqual(res["plan_tier"], "Pro 20x")
        self.assertEqual(res["reset_cards"], 1)


class CodexActivityTest(unittest.TestCase):
    def test_main_and_nested_children_count_once_and_stale_turns_do_not_count(self):
        ids = [f"1a2b3c4d-0000-0000-0000-{i:012d}" for i in range(8)]
        root, child, nested, stale, done, closed, archived, unknown = ids
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
                db.executescript("""CREATE TABLE threads(id TEXT, archived INTEGER, source TEXT);
                    CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT, status TEXT);""")
                db.executemany("INSERT INTO threads VALUES (?,?,?)",
                               [(key, int(key == archived), "appServer" if key == root else "subAgent") for key in ids])
                db.executemany("INSERT INTO thread_spawn_edges VALUES (?,?,?)", [
                    (root, child, "open"), (child, nested, "open"), (root, nested, "open"),
                    *[(root, key, "open") for key in (stale, done, archived, unknown)], (root, closed, "closed"),
                ])
            with closing(sqlite3.connect(home / "thread_history_1.sqlite")) as db, db:
                db.execute("CREATE TABLE thread_turns(thread_id TEXT, rollout_ordinal INTEGER, status TEXT)")
                db.executemany("INSERT INTO thread_turns VALUES (?,?,?)",
                               [(key, 1, "inProgress") for key in ids if key != unknown] + [(done, 2, "completed")])
            live = {root, child, nested, done, closed, archived}
            self.assertEqual(active_agents(home, lambda path: path.stem in live), (1, 2))
            live.add(unknown)
            self.assertIsNone(active_agents(home, lambda path: path.stem in live))
            self.assertIsNone(active_agents(home / "absent", lambda path: False))


class CodexUsageTest(unittest.TestCase):
    since = 1700000000

    def test_recent_quota_receipt_preserves_observation_time_and_account(self):
        (self.home / "auth.json").write_text(json.dumps({"tokens": {"account_id": "active"}}), encoding="utf-8")
        def observation(offset, used, reset):
            return self.record(offset, "event_msg", type="token_count", rate_limits={"limit_id": "codex",
                               "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": reset}})
        reset = self.since + 10000
        self.rollout("match", [self.record(0, "session_meta", creator_account_id="active"),
                     observation(15, 7, reset), observation(20, 8, reset), observation(22, 9, self.since+24)])
        self.rollout("other", [self.record(0, "session_meta", creator_account_id="other"), observation(24, 90, reset)])
        self.assertEqual(recent_quota_receipt(self.home, 30, self.since + 25),
                         (self.since+20, [{"minutes": 10080, "used": 8, "reset": reset}]))
        self.assertIsNone(recent_quota_receipt(self.home, 30, self.since + 60))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.sessions = self.home / "sessions"
        self.sessions.mkdir()
        self.state = self.home / "state_5.sqlite"
        self.ledger = self.home / "usage.sqlite"
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE threads(id TEXT, rollout_path TEXT, model TEXT, updated_at INTEGER)")

    def rollout(self, name, lines):
        path = self.sessions / (name + ".jsonl")
        path.write_text("".join(lines), encoding="utf-8")
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT INTO threads VALUES (?,?,?,?)", (name, str(path), "fallback", self.since + 100))
        return path

    def record(self, elapsed, kind, **payload):
        stamp = datetime.fromtimestamp(self.since + elapsed, timezone.utc).isoformat()
        return json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n"

    def receipt(self, elapsed, response, tokens, output, total, turn="t1", thread="main"):
        return self.record(elapsed, "token_usage_record", response_id=response, turn_id=turn, thread_id=thread,
                           usage={"total_tokens": tokens, "output_tokens": output},
                           turn_token_usage={"total_tokens": total})

    def test_weighted_tps_excludes_tool_wait_cutoff_settings_changes_and_missing_receipts(self):
        self.rollout("main", [
            self.record(-10, "turn_context", turn_id="t1", model="gpt-example"),
            self.receipt(-5, "pre", 50, 10, 50),
            self.receipt(1, "a", 100, 50, 150),
            self.record(10, "response_item", type="function_call", call_id="tool"),
            self.receipt(11, "b", 200, 100, 350),
            self.record(31, "response_item", type="function_call_output", call_id="tool"),
            self.receipt(61, "c", 180, 90, 530),
            self.record(62, "event_msg", type="stream_error"),
            self.receipt(102, "d", 100, 90, 630),
            self.receipt(112, "e", 100, 90, 780),
            self.record(113, "turn_context", turn_id="t1", model="other-model"),
            self.receipt(115, "f", 150, 100, 930),
        ])
        meter = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(meter.refresh(now=self.since + 115), {
            "peak_history": {"end": self.since + 100, "values": [None] * 55 + [10.0, 10.0, 10.0, 3.0, 3.0]},
            "since": self.since, "tokens": 830, "calls": 6, "top_model": "gpt-example", "tps": 4.75,
            "recent_peak": {"tps": 3.0, "at": self.since + 61},
            "models": [{"model": "gpt-example", "calls": 5}, {"model": "other-model", "calls": 1}],
        })
        self.assertEqual(meter.refresh(now=self.since + 65)["recent_peak"]["tps"], 10.0)
        self.assertNotIn("recent_peak", meter.refresh(now=self.since + 121))

    def test_api_value_rates_and_legacy_receipt_replay(self):
        usage = {"input_tokens": 1000, "cached_input_tokens": 800, "cache_write_input_tokens": 100,
                 "output_tokens": 10, "total_tokens": 1010}
        self.assertEqual(api_nanos("gpt-6.2-astra", usage, 1010), 2_520_000)
        self.assertEqual(api_nanos("gpt-6.2-sol", {"input_tokens": 272001, "cached_input_tokens": 272000,
                                                 "output_tokens": 1}, 272002), 54_419_000)
        self.assertIsNone(api_nanos("codex-auto-review", usage, 1010))
        self.rollout("priced", [self.record(0, "turn_context", turn_id="t1", model="gpt-6.2-astra"),
                               self.record(1, "token_usage_record", response_id="priced-1", usage=usage)])
        meter = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(meter.refresh()["api_value_nanos"], 2_520_000)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            for table in ("api_replays", "api_receipts", "api_totals"):
                db.execute(f"DELETE FROM {table}")
        sample = UsageMeter(self.home, self.ledger, self.since).refresh()
        self.assertEqual((sample["calls"], sample["tokens"], sample["api_priced_tokens"], sample["api_value_nanos"]),
                         (1, 1010, 1010, 2_520_000))

    def test_speed_pricing_replays_history_and_survives_checkpoints(self):
        thread = "sample-thread"
        model = "gpt-6.2-sol"
        usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10, "total_tokens": 110}
        def config(t, tier):
            return self.record(t, "event_msg", type="thread_settings_applied", thread_id=thread,
                               thread_settings={"model": model, "service_tier": tier})
        def receipt(t, ident, **extra):
            return self.record(t, "token_usage_record", thread_id=thread, response_id=ident, usage=usage, **extra)
        path = self.rollout("speeds", [self.record(0, "turn_context", turn_id="turn", model=model),
                            config(1, "priority"), receipt(2, "a"), config(3, "ultrafast"), receipt(4, "b")])
        meter = UsageMeter(self.home, self.ledger, self.since)
        meter.refresh(now=self.since+5)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            for table in ("api_speed_replays", "api_speed_receipts", "api_speed_totals", "model_speed_totals"):
                db.execute(f"DELETE FROM {table}")
        restarted = UsageMeter(self.home, self.ledger, self.since)
        sample = restarted.refresh(now=self.since+5)
        self.assertEqual((sample["api_value_nanos"], sample["api_speed_nanos"], sample["calls"]), (1500000,900000,2))
        with path.open("a", encoding="utf-8") as f:
            f.write(receipt(6, "c", service_tier="default") + receipt(7, "d"))
        sample = UsageMeter(self.home, self.ledger, self.since).refresh(now=self.since+8)
        self.assertEqual((sample["api_value_nanos"],sample["api_speed_nanos"],sample["calls"]), (2700000,1500000,4))
        self.assertEqual(sample["models"][0]["speeds"], {"fast": 1, "ultrafast": 2, "standard": 1})
        rollout = Rollout()
        rollout.tier_settings[thread] = [model, "ultrafast"]
        self.assertIsNone(rollout.speed_multiplier({"thread_id": "other"}, model, self.since))
        self.assertIsNone(rollout.speed_multiplier({"thread_id": thread}, "gpt-6.2-astra", self.since))
        for offset, factor in ((-1, 3), (0, 6)):
            self.assertEqual(rollout.speed_multiplier({"thread_id": thread}, model, ULTRAFAST_LIST_PRICE_START + offset),
                             ("ultrafast", factor, 1))

    def test_checkpoint_duplicate_receipts_and_missing_tool_output(self):
        context = self.record(0, "turn_context", turn_id="t1", model="gpt-example")
        first = self.receipt(2, "a", 20, 10, 20)
        second = self.receipt(12, "b", 30, 20, 50)
        main = self.rollout("main", [context, self.record(1, "response_item", type="custom_tool_call", call_id="lost"),
                                     first, second[:-5]])
        self.rollout("fork", [context, first])
        meter = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(meter.refresh(now=self.since + 12)["calls"], 1)
        with main.open("a", encoding="utf-8") as stream:
            stream.write(second[-5:])
        second_sample = meter.refresh(now=self.since + 12)
        self.assertEqual(second_sample["calls"], 2)
        self.assertIsNone(second_sample["tps"])
        with main.open("a", encoding="utf-8") as stream:
            stream.write(self.receipt(22, "c", 40, 30, 90))
        restarted = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(restarted.refresh(now=self.since + 22), {
            "peak_history": {"end": self.since + 20, "values": [None] * 60},
            "since": self.since, "tokens": 90, "calls": 3, "top_model": "gpt-example", "tps": 3.0,
            "recent_peak": {"tps": 3.0, "at": self.since + 22},
            "models": [{"model": "gpt-example", "calls": 3}],
        })

    def test_task_receipt_outbox_includes_descendants_and_survives_restart(self):
        root, child, nested = [f"12340000-0000-0000-0000-{n:012d}" for n in range(3)]
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE thread_spawn_edges(child_thread_id TEXT, parent_thread_id TEXT, status TEXT)")
            db.executemany("INSERT INTO thread_spawn_edges VALUES (?,?,?)",
                           [(child, root, "closed"), (nested, child, "closed")])
        event = self.receipt(3, "new", 80, 25, 80, thread=nested)
        self.rollout("nested", [event])
        self.rollout("fork", [event])
        meter = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(meter.refresh(now=self.since+4)["tokens"], 80)
        pending = meter.pending_task_receipts()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1:], (session_fingerprint(root), self.since+3, 80))
        restarted = UsageMeter(self.home, self.ledger, self.since)
        self.assertEqual(restarted.pending_task_receipts(), pending)
        restarted.acknowledge_task_receipts(pending)
        self.assertEqual(restarted.pending_task_receipts(), [])

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_reads_extended_windows_rollout_paths_in_codex_home(self):
        thread = "12340000-0000-0000-0000-000000000001"
        path = self.rollout("extended", [self.receipt(2, "extended-1", 75, 20, 75, thread=thread)])
        prefix = "\\\\?\\"
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE threads SET rollout_path=?", (prefix + str(path),))
        meter = UsageMeter(self.home, self.ledger, self.since)
        self.assertIsNone(meter.confined_path(prefix + str(self.home / "unrelated.jsonl")))
        self.assertEqual(meter.refresh(now=self.since+2)["tokens"], 75)
        self.assertEqual(meter.pending_task_receipts()[0][1], session_fingerprint(thread))


class ZipTest(unittest.TestCase):
    def test_zip_cannot_escape_the_workspace(self):
        with tempfile.TemporaryDirectory() as root:
            memory = io.BytesIO()
            with zipfile.ZipFile(memory, "w") as bundle:
                bundle.writestr("../escape", "no")
            with self.assertRaises(ValueError):
                expand_zip(memory, Path(root) / "project", 1024)
            self.assertFalse((Path(root) / "escape").exists())


if __name__ == "__main__":
    unittest.main()
