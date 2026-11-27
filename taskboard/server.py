"""Task board for compute-relay. Run with python -m taskboard.server."""
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen


WEB = Path(__file__).with_name("web")
BASE = "/tasks/"
KEY = re.compile(r"[0-9a-f]{32}")
GITHUB = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:pull|issues)/[0-9]+(?:[?#][^\s]*)?")
STATES = {"waiting", "working", "reply", "delivered"}
SUBMIT_ROLES = ("owner", "invite", "agent")
MAX_STORAGE = 1024 * 1024 * 1024
MAX_FILES = 12
MAX_BODY = 256 * 1024
ACTIVE_RUNS = ("submitting", "pending", "running")
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, github TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting', note TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, updated REAL NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS updates (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    target TEXT NOT NULL, command TEXT NOT NULL, timeout INTEGER NOT NULL, created REAL NOT NULL,
    relay_id TEXT UNIQUE, state TEXT NOT NULL, exit_code INTEGER, output TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL, scope TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id), update_id INTEGER REFERENCES updates(id),
    run_id TEXT REFERENCES runs(id), created REAL NOT NULL, ready INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_for_task ON files(task_id, update_id, run_id);
CREATE INDEX IF NOT EXISTS updates_for_task ON updates(task_id, id);
CREATE INDEX IF NOT EXISTS runs_for_task ON runs(task_id, created);
"""


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def field(data, name, limit):
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise Problem(400, f"{name} 格式无效或超出长度限制")
    if name != "body" or not value.strip():
        return value.strip()
    return value


def first_line(text):
    return next((line.strip().lstrip("# ")[:160] for line in text.splitlines() if line.strip()), "")


def file_ids(data):
    ids = data.get("files", [])
    if (not isinstance(ids, list) or len(ids) > MAX_FILES
            or any(not isinstance(item, str) or not KEY.fullmatch(item) for item in ids)
            or len(set(ids)) != len(ids)):
        raise Problem(400, "附件列表无效")
    return ids


class Board:
    def __init__(self):
        self.root = Path(os.environ.get("TASKBOARD_DATA", "taskboard-data")).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.files = self.root / "files"
        self.files.mkdir(exist_ok=True)
        self.public = os.environ.get("TASKBOARD_PUBLIC_URL", "http://127.0.0.1:8790/tasks").rstrip("/")
        self.secret = os.environ["TASKBOARD_SECRET"].encode("ascii")
        if len(self.secret) < 32:
            raise ValueError("TASKBOARD_SECRET must contain at least 32 characters")
        self.relay_url = os.environ.get("TASKBOARD_RELAY_URL", "http://127.0.0.1:8787").rstrip("/")
        self.relay_token = os.environ.get("TASKBOARD_RELAY_ADMIN", "")
        self.target = os.environ.get("TASKBOARD_TARGET", "taskboard-la")
        self.worker = os.environ.get("TASKBOARD_WORKER", "/opt/compute-relay-taskboard/current/taskboard/worker.py")
        self.changed = threading.Condition()
        self.upload_lock = threading.Lock()
        self.active_uploads = set()
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            for pending in db.execute("SELECT id, task_id FROM runs WHERE state='submitting'").fetchall():
                db.execute("UPDATE runs SET state='unknown' WHERE id=?", (pending["id"],))
                self.touch(db, pending["task_id"])

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.root / "board.sqlite3", timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def token(self, role, ident=""):
        return hmac.new(self.secret, f"{role}:{ident}".encode(), hashlib.sha256).hexdigest()

    def matches(self, supplied, role, ident=""):
        return bool(supplied and supplied.isascii() and hmac.compare_digest(supplied, self.token(role, ident)))

    def role(self, supplied, task_id=""):
        for role in SUBMIT_ROLES:
            if self.matches(supplied, role):
                return role
        if task_id and self.matches(supplied, "view", task_id):
            return "view"
        return ""

    def link(self, role, task_id=""):
        path = f"/t/{task_id}" if task_id else "/"
        return f"{self.public}{path}#token={self.token(role, task_id)}"

    def notify(self):
        with self.changed:
            self.changed.notify_all()

    @staticmethod
    def task(db, ident):
        row = db.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise Problem(404, "找不到这条任务")
        return row

    @staticmethod
    def touch(db, ident, state=None, note=None):
        if state is None:
            db.execute("UPDATE tasks SET version=version+1 WHERE id=?", (ident,))
        else:
            db.execute("UPDATE tasks SET version=version+1, state=?, note=?, updated=? WHERE id=?",
                       (state, note, time.time(), ident))

    @staticmethod
    def files_for(db, task_id):
        return db.execute("SELECT * FROM files WHERE task_id=? AND ready=1 ORDER BY created, id", (task_id,))

    @staticmethod
    def file_info(row):
        return {key: row[key] for key in ("id", "name", "size")}

    def wait(self, task_id, version):
        def changed():
            with self.db() as db:
                return self.task(db, task_id)["version"] != version

        with self.changed:
            return self.changed.wait_for(changed, timeout=20)

    def detail(self, task_id, owner):
        with self.db() as db:
            db.execute("BEGIN")
            task = dict(self.task(db, task_id))
            task["files"] = []
            task["updates"] = [dict(row, files=[]) for row in db.execute(
                "SELECT * FROM updates WHERE task_id=? ORDER BY id DESC", (task_id,))]
            entries = {row["id"]: row for row in task["updates"]}
            fields = "*" if owner else "id, target, state, exit_code, created"
            task["runs"] = [dict(row, files=[]) for row in db.execute(
                f"SELECT {fields} FROM runs WHERE task_id=? ORDER BY created DESC", (task_id,))]
            runs = {row["id"]: row for row in task["runs"]}
            for row in self.files_for(db, task_id):
                if row["update_id"]:
                    entries[row["update_id"]]["files"].append(self.file_info(row))
                elif row["run_id"]:
                    if owner:
                        runs[row["run_id"]]["files"].append(self.file_info(row))
                else:
                    task["files"].append(self.file_info(row))
        task["share_url"] = self.link("view", task_id)
        task["can_edit"] = owner
        return task

    def upload(self, stream, size, name, scope, run=None):
        if (not name or name in (".", "..") or len(name) > 180 or "/" in name or "\\" in name
                or any(ord(c) < 32 or ord(c) == 127 for c in name)):
            raise Problem(400, "附件名无效")
        if size <= 0:
            raise Problem(400, "附件不能为空")
        ident = secrets.token_hex(16)
        task_id, run_id = (run["task_id"], run["id"]) if run else (None, None)
        now = time.time()
        with self.upload_lock:
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                expired = [row["id"] for row in db.execute(
                    "SELECT id FROM files WHERE (task_id IS NULL OR ready=0) AND created<?",
                    (now - 86400,)) if row["id"] not in self.active_uploads]
                db.executemany("DELETE FROM files WHERE id=?", [(item,) for item in expired])
            for item in expired:
                (self.files / item).unlink(missing_ok=True)
            if size > shutil.disk_usage(self.files).free:
                raise Problem(507, "服务器剩余磁盘空间不足")
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                used = db.execute("SELECT COALESCE(SUM(size), 0) FROM files").fetchone()[0]
                if used + size > MAX_STORAGE:
                    raise Problem(507, "任务板剩余附件空间不足（总配额 1 GiB）")
                if run and db.execute("SELECT COUNT(*) FROM files WHERE run_id=?", (run_id,)).fetchone()[0] >= MAX_FILES:
                    raise Problem(400, "每次运行最多保留 12 个附件")
                db.execute("""INSERT INTO files(id, name, size, scope, task_id, run_id, created)
                              VALUES (?, ?, ?, ?, ?, ?, ?)""",
                           (ident, name, size, scope, task_id, run_id, now))
            self.active_uploads.add(ident)
        path = self.files / ident
        try:
            with path.open("xb") as out:
                # Reserve the space up front when the filesystem supports it.
                if hasattr(os, "posix_fallocate"):
                    try:
                        os.posix_fallocate(out.fileno(), 0, size)
                    except OSError as exc:
                        if exc.errno not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
                            raise
                while size:
                    block = stream.read(min(size, 256 * 1024))
                    if not block:
                        raise Problem(400, "附件上传中断")
                    out.write(block)
                    size -= len(block)
            with self.db() as db:
                db.execute("UPDATE files SET ready=1, created=? WHERE id=?", (time.time(), ident))
                if task_id:
                    self.touch(db, task_id)
        except Exception as exc:
            path.unlink(missing_ok=True)
            with self.db() as db:
                db.execute("DELETE FROM files WHERE id=?", (ident,))
            if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise Problem(507, "服务器剩余磁盘空间不足") from None
            raise
        finally:
            with self.upload_lock:
                self.active_uploads.discard(ident)
        if task_id:
            self.notify()
        return {"id": ident, "name": name}

    def attach(self, db, ids, scope, task_id, update_id=None):
        for ident in ids:
            row = db.execute("SELECT * FROM files WHERE id=? AND ready=1", (ident,)).fetchone()
            staged = row and row["task_id"] is None and row["scope"] == scope
            run_output = (row and update_id and row["task_id"] == task_id
                          and row["run_id"] and row["update_id"] is None)
            if not (staged or run_output):
                raise Problem(400, "附件已使用或不存在")
            db.execute("UPDATE files SET task_id=?, update_id=? WHERE id=?", (task_id, update_id, ident))

    def create(self, data, scope):
        title = field(data, "title", 180)
        body = field(data, "body", 100_000)
        github = field(data, "github", 2048)
        ids = file_ids(data)
        if github and not GITHUB.fullmatch(github):
            raise Problem(400, "请输入 GitHub PR 或 Issue 地址，其他链接可以放在 Markdown 里")
        if not (body or github or ids):
            raise Problem(400, "写一段说明、贴一个 GitHub 链接或上传一个附件即可")
        ident, now = secrets.token_hex(16), time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not title:
                title = first_line(body) or github.split("github.com/", 1)[-1][:180]
                if not title and ids:
                    row = db.execute("SELECT name FROM files WHERE id=?", (ids[0],)).fetchone()
                    title = row["name"] if row else ""
            db.execute("INSERT INTO tasks(id, title, body, github, created, updated) VALUES (?, ?, ?, ?, ?, ?)",
                       (ident, title or "新任务", body, github, now, now))
            self.attach(db, ids, scope, ident)
        self.notify()
        return {"id": ident, "share_url": self.link("view", ident)}

    def update(self, task_id, data):
        kind = field(data, "kind", 20) or "progress"
        state = field(data, "state", 20)
        body = field(data, "body", 100_000)
        ids = file_ids(data)
        if kind not in ("progress", "delivery") or (state and state not in STATES):
            raise Problem(400, "进度类型或状态无效")
        if kind == "delivery" and not (body or ids):
            raise Problem(400, "请填写交付说明或添加附件")
        if kind == "progress" and (ids or not (body or state)):
            raise Problem(400, "请选择状态或填写进度")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.task(db, task_id)
            state = state or ("delivered" if kind == "delivery" else previous["state"])
            update_id = db.execute(
                "INSERT INTO updates(task_id, kind, state, body, created) VALUES (?,?,?,?,?)",
                (task_id, kind, state, body, time.time())).lastrowid
            self.attach(db, ids, "owner", task_id, update_id)
            note = first_line(body) or ("已发布附件" if ids else "")
            self.touch(db, task_id, state, note)
        self.notify()
        return {"id": update_id}

    def add_inputs(self, task_id, data):
        ids = file_ids(data)
        if not ids:
            raise Problem(400, "请添加附件")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.task(db, task_id)
            count = db.execute("""SELECT COUNT(*) FROM files WHERE task_id=?
                                  AND update_id IS NULL AND run_id IS NULL""", (task_id,)).fetchone()[0]
            if count + len(ids) > MAX_FILES:
                raise Problem(400, "每条任务最多可添加 12 个输入附件")
            self.attach(db, ids, "owner", task_id)
            self.touch(db, task_id)
        self.notify()
        return {"ok": True}

    def relay(self, path, data=None):
        request = Request(self.relay_url + path,
                          data=None if data is None else json.dumps(data).encode(),
                          headers={"Authorization": f"Bearer {self.relay_token}", "Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def compute(self):
        if not self.relay_token:
            return {"target": self.target, "online": False, "reachable": False}
        try:
            workers = self.relay("/api/workers")["workers"]
        except (OSError, ValueError, KeyError):
            return {"target": self.target, "online": False, "reachable": False}
        worker = next((row for row in workers if row["name"] == self.target and row["online"]), None)
        return {"target": self.target, "online": bool(worker), "reachable": True,
                "busy": bool(worker and worker["current_job"])}

    def start(self, task_id, data):
        command = field(data, "command", 6000)
        timeout = data.get("timeout", 300)
        if not command or type(timeout) is not int or not 5 <= timeout <= 3600:
            raise Problem(400, "请填写命令和 5 到 3600 秒的运行时限")
        if not self.compute()["online"]:
            raise Problem(409, "等待执行节点上线")
        run_id = secrets.token_hex(16)
        with self.db() as db:
            self.task(db, task_id)
            db.execute("""INSERT INTO runs(id, task_id, target, command, timeout, created, state)
                          VALUES (?,?,?,?,?,?,'submitting')""",
                       (run_id, task_id, self.target, command, timeout, time.time()))
            self.touch(db, task_id)
        self.notify()
        try:
            relay_id = self.relay("/api/jobs", {
                "command": ["/usr/bin/python3", self.worker], "shell": False,
                "target": self.target, "label": f"taskboard/{run_id}", "timeout": timeout + 300,
                "env": {"TASKBOARD_RUN_ID": run_id, "TASKBOARD_RUN_TOKEN": self.token("run", run_id)},
            })["job_id"]
        except (OSError, ValueError, KeyError):
            self.save_run(run_id, task_id, "unknown", None, "", None)
            return {"id": run_id, "state": "unknown"}
        self.save_run(run_id, task_id, "pending", None, "", relay_id)
        return {"id": run_id, "state": "pending", "relay_id": relay_id}

    def execution(self, token, run_id):
        if not self.matches(token, "run", run_id):
            raise Problem(401, "运行链接无效")
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if (not row or row["state"] not in (*ACTIVE_RUNS, "unknown")
                    or time.time() > row["created"] + row["timeout"] + 7200):
                raise Problem(409, "运行链接已失效")
            return dict(row)

    def manifest(self, run):
        with self.db() as db:
            task = self.task(db, run["task_id"])
            inputs = db.execute("""SELECT * FROM files WHERE task_id=? AND ready=1
                                   AND update_id IS NULL AND run_id IS NULL ORDER BY created, id""",
                                (run["task_id"],))
            return {"command": run["command"], "timeout": run["timeout"], "body": task["body"],
                    "github": task["github"], "files": [self.file_info(row) for row in inputs]}

    def save_run(self, run_id, task_id, state, exit_code, output, relay_id):
        with self.db() as db:
            row = db.execute("SELECT state, exit_code, output, relay_id FROM runs WHERE id=?", (run_id,)).fetchone()
            if tuple(row) == (state, exit_code, output, relay_id):
                return
            db.execute("UPDATE runs SET state=?, exit_code=?, output=?, relay_id=? WHERE id=?",
                       (state, exit_code, output, relay_id, run_id))
            self.touch(db, task_id)
        self.notify()

    def sync(self):
        while True:
            try:
                with self.db() as db:
                    runs = db.execute("SELECT * FROM runs WHERE relay_id IS NOT NULL AND state IN ('pending','running')").fetchall()
                for run in runs:
                    try:
                        job = self.relay("/api/jobs/" + quote(run["relay_id"], safe=""))
                        state, code, output = job["status"], job["exit_code"], job["output"][-32_768:]
                    except HTTPError as exc:
                        if exc.code != 404:
                            continue
                        state, code, output = "unknown", run["exit_code"], run["output"]
                    except (OSError, ValueError, KeyError):
                        continue
                    self.save_run(run["id"], run["task_id"], state, code, output, run["relay_id"])
            except Exception:
                logging.exception("Could not synchronize jobs")
            time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def log_message(self, fmt, *args):
        if args and len(args) > 1 and str(args[1]).isdigit() and int(args[1]) >= 500:
            logging.warning("Task board HTTP %s", args[1])

    def response(self, code, mime, size, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def reply(self, code, payload=None):
        content = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        self.response(code, "application/json; charset=utf-8", len(content))
        if content:
            self.wfile.write(content)

    def length(self):
        try:
            value = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            raise Problem(411, "缺少有效的内容长度") from None
        if value < 0 or self.headers.get("Transfer-Encoding"):
            raise Problem(400, "内容长度无效")
        return value

    def data(self):
        size = self.length()
        if size > MAX_BODY:
            raise Problem(413, "文字内容过长")
        if self.headers.get_content_type() != "application/json":
            raise Problem(415, "需要 JSON 格式")
        try:
            data = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            raise Problem(400, "JSON 格式无效") from None
        if not isinstance(data, dict):
            raise Problem(400, "需要 JSON 对象")
        return data

    def handle_request(self):
        try:
            self.route()
        except Problem as exc:
            self.reply(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception("Task board request failed")
            self.reply(500, {"error": "任务板暂时无法处理请求"})

    def asset(self, name, mime):
        content = (WEB / name).read_bytes()
        self.response(200, mime, len(content), {
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' blob:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        })
        self.wfile.write(content)

    def attachment(self, task_id, file_id, owner=False, input_only=False):
        board = self.server.board
        with board.db() as db:
            row = db.execute("SELECT * FROM files WHERE id=? AND task_id=? AND ready=1",
                             (file_id, task_id)).fetchone()
        if (not row or (input_only and (row["update_id"] or row["run_id"]))
                or (not owner and row["run_id"] and not row["update_id"])):
            raise Problem(404, "找不到这份附件")
        return row

    def download(self, task_id, file_id, owner=False, input_only=False):
        row = self.attachment(task_id, file_id, owner, input_only)
        board = self.server.board
        with (board.files / row["id"]).open("rb") as src:
            name = quote(row["name"], safe="")
            self.response(200, "application/octet-stream", row["size"],
                          {"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})
            shutil.copyfileobj(src, self.wfile, 256 * 1024)

    def route(self):
        board = self.server.board
        url = urlsplit(self.path)
        if url.path == BASE.rstrip("/") and self.command == "GET":
            self.response(308, "text/plain", 0, {"Location": BASE})
            return
        if not url.path.startswith(BASE):
            raise Problem(404, "找不到页面")
        path = url.path[len(BASE):].strip("/").split("/")
        qs = parse_qs(url.query)
        authorization = self.headers.get("Authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            token = ""
        get = self.command == "GET"
        if get and path == ["healthz"]:
            self.reply(200, {"ok": True})
            return
        if get and (path in ([""], ["new"]) or (len(path) == 2 and path[0] == "t" and KEY.fullmatch(path[1]))):
            return self.asset("index.html", "text/html; charset=utf-8")
        if get and path in (["board.css"], ["board.js"]):
            mime = "text/css" if path[0].endswith(".css") else "text/javascript"
            return self.asset(path[0], mime + "; charset=utf-8")
        if get and len(path) == 3 and path[0] == "download" and all(KEY.fullmatch(part) for part in path[1:]):
            task_id, file_id = path[1:]
            expires = qs.get("expires", [""])[0]
            ticket = qs.get("ticket", [""])[0]
            if (not re.fullmatch(r"[0-9]{1,12}", expires) or int(expires) < time.time()
                    or not board.matches(ticket, "download", f"{task_id}:{file_id}:{expires}")):
                raise Problem(401, "下载链接无效或已过期")
            return self.download(task_id, file_id, owner=True)
        if len(path) < 2 or path[0] != "api":
            raise Problem(404, "找不到页面")
        route = path[1]
        task_id = path[2] if route == "tasks" and len(path) >= 3 and KEY.fullmatch(path[2]) else ""
        role = board.role(token, task_id)
        if route == "runs" and 3 <= len(path) <= 5 and KEY.fullmatch(path[2]):
            run = board.execution(token, path[2])
            if get and len(path) == 3:
                return self.reply(200, board.manifest(run))
            if path[3:] == ["files"] and not get:
                return self.reply(201, board.upload(self.rfile, self.length(),
                                  qs.get("name", [""])[0], "run", run))
            if get and len(path) == 5 and path[3] == "files" and KEY.fullmatch(path[4]):
                return self.download(run["task_id"], path[4], input_only=True)
            raise Problem(404, "找不到运行接口")
        if not role:
            raise Problem(401, "请打开带访问令牌的任务链接")
        owner = role == "owner"
        if get and path[1:] == ["session"]:
            return self.reply(200, {"role": role, **({"invite_url": board.link("invite")} if owner else {})})
        if get and path[1:] == ["compute"] and owner:
            return self.reply(200, board.compute())
        if not get and path[1:] == ["uploads"] and role in SUBMIT_ROLES:
            return self.reply(201, board.upload(self.rfile, self.length(), qs.get("name", [""])[0], role))
        if path[1:] == ["tasks"]:
            if get and owner:
                with board.db() as db:
                    tasks = [dict(row) for row in db.execute(
                        "SELECT id,title,state,note,created,updated FROM tasks ORDER BY updated DESC, id")]
                return self.reply(200, {"tasks": tasks})
            if not get and role in SUBMIT_ROLES:
                return self.reply(201, board.create(self.data(), role))
        if task_id and role in ("owner", "view"):
            if get and len(path) == 3:
                after = qs.get("after", [""])[0]
                if re.fullmatch(r"[0-9]{1,15}", after) and not board.wait(task_id, int(after)):
                    return self.reply(204)
                return self.reply(200, board.detail(task_id, owner))
            if get and len(path) == 5 and path[3] == "files" and KEY.fullmatch(path[4]):
                return self.download(task_id, path[4], owner)
            if get and len(path) == 6 and path[3] == "files" and KEY.fullmatch(path[4]) and path[5] == "link":
                file_id = path[4]
                self.attachment(task_id, file_id, owner)
                expiry = int(time.time()) + 600
                ticket = board.token("download", f"{task_id}:{file_id}:{expiry}")
                return self.reply(200, {"url": f"{BASE}download/{task_id}/{file_id}?expires={expiry}&ticket={ticket}"})
            if not get and owner and path[3:] == ["updates"]:
                return self.reply(201, board.update(task_id, self.data()))
            if not get and owner and path[3:] == ["inputs"]:
                return self.reply(201, board.add_inputs(task_id, self.data()))
            if not get and owner and path[3:] == ["runs"]:
                return self.reply(201, board.start(task_id, self.data()))
        raise Problem(403, "此链接没有该项权限")


def main():
    board = Board()
    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("TASKBOARD_PORT", "8790"))), Handler)
    server.board = board
    threading.Thread(target=board.sync, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
