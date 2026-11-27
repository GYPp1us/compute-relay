import io
import json
import os
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from taskboard.client import register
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
        viewer = urlsplit(created["share_url"]).fragment.split("=", 1)[1]
        self.request("tasks", token, status=403)
        self.request(task + "/updates", token, {"body": "cannot edit"}, status=403)
        view = self.request(task, viewer)
        self.assertEqual(view["state"], "waiting")
        self.assertEqual(view["body"], "# Task")
        path = task + "/files/" + view["files"][0]["id"]
        ticket = self.request(path + "/link", viewer)["url"]
        self.assertEqual(self.request(ticket, raw=True), b"agent attachment")
        self.request(ticket + "0", status=401)

    def test_invite_upload_progress_and_delivery_permissions(self):
        self.request("tasks", status=401)
        self.request("tasks", self.invite, status=403)
        input_id = self.file(self.invite, "project.zip", b"package bytes")
        created = self.request("tasks", self.invite, {"files": [input_id]}, status=201)
        url = urlsplit(created["share_url"])
        viewer = url.fragment.split("=", 1)[1]
        task = "tasks/" + created["id"]
        initial = self.request(task, viewer)
        self.assertEqual(initial["title"], "project.zip")
        self.assertEqual(self.request(task + "/files/" + input_id, viewer, raw=True), b"package bytes")
        self.request(task + "/updates", viewer, {"body": "blocked"}, status=403)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.request, task + "?after=" + str(initial["version"]), viewer)
            self.request(task + "/updates", self.owner, {"state": "working", "body": "**building**"}, status=201)
            self.assertEqual(future.result(timeout=4)["note"], "**building**")
        self.request("tasks", self.invite, {"files": [input_id]}, status=400)
        self.assertEqual(len(self.request("tasks", self.owner)["tasks"]), 1)
        output_id = self.file(self.owner, "build.txt", b"finished")
        self.request(task + "/updates", self.owner, {"kind": "delivery", "files": [output_id]}, status=201)
        self.assertEqual(self.request(task, viewer)["state"], "delivered")
        self.assertEqual(self.request(task + "/files/" + output_id, viewer, raw=True), b"finished")

    def test_url_only_and_run_scoped_staging(self):
        one = self.request("tasks", self.invite, {"github": "https://github.com/example/demo/issues/2"}, status=201)
        two = self.request("tasks", self.invite, {"body": "Markdown only"}, status=201)
        task = "tasks/" + one["id"]
        other = "tasks/" + two["id"]
        viewer = urlsplit(one["share_url"]).fragment.split("=", 1)[1]
        self.request(other, viewer, status=401)
        self.request(task + "/runs", self.owner, {"command": "echo test"}, status=409)
        upload = self.file(self.owner, "sources.zip", b"repo snapshot")
        self.request(task + "/inputs", self.owner, {"files": [upload]}, status=201)

        def relay(path, data=None):
            if path == "/api/workers":
                return {"workers": [{"name": "test-node", "online": True, "current_job": None}]}
            self.assertEqual(path, "/api/jobs")
            self.assertEqual(data["target"], "test-node")
            self.assertFalse(data["shell"])
            self.worker_token = data["env"]["TASKBOARD_RUN_TOKEN"]
            return {"job_id": "fake-relay"}

        with patch.object(self.board, "relay", side_effect=relay):
            run = self.request(task + "/runs", self.owner, {"command": "echo test"}, status=201)
        run_path = "runs/" + run["id"]
        self.request(run_path, self.owner, status=401)
        manifest = self.request(run_path, self.worker_token)
        self.assertEqual(manifest["files"][0]["id"], upload)
        result = self.request(run_path + "/files?name=result.txt", self.worker_token, b"result", status=201)["id"]
        self.request(task + "/files/" + result, viewer, status=404)
        self.request(other + "/updates", self.owner, {"kind": "delivery", "files": [result]}, status=400)
        self.request(task + "/updates", self.owner, {"kind": "delivery", "files": [result]}, status=201)
        self.assertEqual(self.request(task + "/files/" + result, viewer, raw=True), b"result")
        self.assertNotIn("command", self.request(task, viewer)["runs"][0])
        self.assertEqual(Board().detail(one["id"], False)["state"], "delivered")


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
