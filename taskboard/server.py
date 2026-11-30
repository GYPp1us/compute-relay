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
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen

from .codex_usage import MODEL, MODEL_SAMPLE_LIMIT, PEAK_POINTS, PEAK_STEP, PEAK_WINDOW_SECONDS, RECEIPT_BATCH


WEB = Path(__file__).with_name("web")
BASE = "/tasks/"
KEY = re.compile(r"[0-9a-f]{32}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
GITHUB = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:pull|issues)/[0-9]+(?:[?#][^\s]*)?")
TASK_CONTENT_FIELDS = {"title": 180, "public_title": 180, "body": 100_000, "github": 2048}
STATES = {"waiting", "working", "reply", "completed"}
SUBMIT_ROLES = ("owner", "invite", "agent")
MAX_STORAGE = 1024 * 1024 * 1024
MAX_FILES = 12
MAX_BODY = 256 * 1024
ACTIVE_RUNS = ("submitting", "pending", "running")
WORKER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
AGENT_WINDOW = 120
CODEX_REPORT_WINDOW = 45
STEP_STATES = {"pending", "active", "done"}
QUOTA_STATES = {"normal", "exhausted"}
QUOTA_FIELDS = {"state", "reset_cards", "plan_tier", "subscription_expires_at", "banner_message"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, worker_name TEXT NOT NULL UNIQUE,
    cpu INTEGER, memory INTEGER, disk INTEGER, sampled REAL,
    mode TEXT NOT NULL DEFAULT 'relay', hardware TEXT NOT NULL DEFAULT '{}', in_use INTEGER,
    codex_active_main INTEGER, codex_active_subagents INTEGER, codex_usage TEXT, codex_usage_sampled REAL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, github TEXT NOT NULL,
    public_title TEXT NOT NULL DEFAULT '',
    public_steps TEXT NOT NULL DEFAULT '[]', plan_revision INTEGER NOT NULL DEFAULT 0, plan_updated REAL,
    machine_id TEXT REFERENCES machines(id), estimate INTEGER,
    state TEXT NOT NULL DEFAULT 'waiting', note TEXT NOT NULL DEFAULT '', listed INTEGER NOT NULL DEFAULT 1,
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
CREATE TABLE IF NOT EXISTS agent_activity (
    name TEXT PRIMARY KEY, seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS codex_claims (
    id INTEGER PRIMARY KEY, session TEXT NOT NULL, started REAL NOT NULL, task_id TEXT REFERENCES tasks(id)
);
CREATE INDEX IF NOT EXISTS codex_claims_by_session ON codex_claims(session, started DESC, id DESC);
CREATE TABLE IF NOT EXISTS counted_task_receipts (
    fingerprint TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS task_session_usage (
    task_id TEXT NOT NULL REFERENCES tasks(id), session TEXT NOT NULL, first_seen REAL NOT NULL,
    tokens INTEGER NOT NULL, calls INTEGER NOT NULL, PRIMARY KEY(task_id,session)
);
CREATE TABLE IF NOT EXISTS quota_status (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL DEFAULT 'normal',
    reset_cards INTEGER NOT NULL DEFAULT 0, plan_tier TEXT NOT NULL DEFAULT '',
    subscription_expires_at REAL, banner_message TEXT NOT NULL DEFAULT '', updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_usage (
    id INTEGER PRIMARY KEY CHECK(id=1), sampled INTEGER NOT NULL, windows TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_usage_history (sampled INTEGER PRIMARY KEY, windows TEXT NOT NULL);
INSERT OR IGNORE INTO quota_usage_history SELECT sampled,windows FROM quota_usage;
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


def github_link(data):
    github = field(data, "github", TASK_CONTENT_FIELDS["github"])
    if github and not GITHUB.fullmatch(github):
        raise Problem(400, "请输入 GitHub PR 或 Issue 地址，其他链接可以放在 Markdown 里")
    return github


def content_revision(task):
    packed = json.dumps([task[name] for name in TASK_CONTENT_FIELDS], ensure_ascii=True)
    return hashlib.sha256(packed.encode("ascii")).hexdigest()


def file_ids(data):
    ids = data.get("files", [])
    if (not isinstance(ids, list) or len(ids) > MAX_FILES
            or any(not isinstance(item, str) or not KEY.fullmatch(item) for item in ids)
            or len(set(ids)) != len(ids)):
        raise Problem(400, "附件列表无效")
    return ids


def percentage(value):
    if type(value) is not int or not 0 <= value <= 100:
        raise Problem(400, "进度和负载必须是 0 到 100 的整数")
    return value


def display_estimate(state, value):
    if state == "completed":
        return 100
    return 0 if state == "waiting" and value is None else value


def task_steps(value):
    if not isinstance(value, list) or len(value) > 48:
        raise Problem(400, "步骤必须是列表，最多可以添加 48 项")
    steps = []
    for item in value:
        if not isinstance(item, dict):
            raise Problem(400, "步骤格式无效")
        label = field(item, "label", 180)
        state = field(item, "state", 20)
        if not label or "\n" in label or "\r" in label or state not in STEP_STATES:
            raise Problem(400, "请输入步骤名称和有效状态")
        steps.append({"label": label, "state": state})
    return steps


def hardware_info(value):
    if not isinstance(value, dict):
        raise Problem(400, "设备规格格式无效")
    result = {}
    for key in ("vcpu", "ram_bytes"):
        number = value.get(key)
        if number is not None:
            if type(number) is not int or not 0 < number <= 2**50:
                raise Problem(400, "设备规格必须是正整数")
            result[key] = number
    gpus = value.get("gpus", [])
    if not isinstance(gpus, list) or len(gpus) > 32:
        raise Problem(400, "GPU 列表格式无效")
    result["gpus"] = []
    for gpu in gpus:
        if not isinstance(gpu, dict):
            raise Problem(400, "GPU 格式无效")
        label = field(gpu, "name", 120)
        memory = gpu.get("vram_bytes")
        if not label or (memory is not None and (type(memory) is not int or not 0 <= memory <= 2**50)):
            raise Problem(400, "GPU 名称或显存容量无效")
        result["gpus"].append({"name": label, "vram_bytes": memory})
    return result


def codex_usage_info(value):
    if not isinstance(value, dict):
        raise Problem(400, "无效的 Codex 用量统计")
    since, tokens, calls, model, tps = (value.get(key) for key in ("since", "tokens", "calls", "top_model", "tps"))
    if (type(since) is not int or not 0 < since <= 253402300799
            or any(type(count) is not int or not 0 <= count <= 2**53 - 1 for count in (tokens, calls))
            or (model is not None and (not isinstance(model, str) or not MODEL.fullmatch(model)))
            or (tps is not None and (type(tps) not in (int, float) or not 0 <= tps <= 2**53 - 1))):
        raise Problem(400, "无效的 Codex 用量统计")
    models = value.get("models", [])
    if not isinstance(models, list) or len(models) > MODEL_SAMPLE_LIMIT:
        raise Problem(400, "无效的 Codex 模型用量分布")
    names = set()
    counts = []
    for item in models:
        name = item.get("model") if isinstance(item, dict) else None
        count = item.get("calls") if isinstance(item, dict) else None
        if (not isinstance(name, str) or not MODEL.fullmatch(name) or name == "unknown" or name in names
                or type(count) is not int or not 0 < count <= calls):
            raise Problem(400, "无效的 Codex 模型用量分布")
        names.add(name)
        entry = {"model": name, "calls": count}
        if "speeds" in item:
            speeds = item["speeds"]
            if (not isinstance(speeds, dict) or not set(speeds) <= {"standard", "fast", "ultrafast"}
                    or any(type(n) is not int or n < 0 for n in speeds.values()) or sum(speeds.values()) > count):
                raise Problem(400, "无效的速度档调用分布")
            entry["speeds"] = speeds
        counts.append(entry)
    if sum(item["calls"] for item in counts) > calls:
        raise Problem(400, "模型调用次数超过总量")
    result = {"since": since, "tokens": tokens, "calls": calls, "top_model": model, "tps": tps, "models": counts}
    if "peak_history" in value:
        history = value["peak_history"]
        if (not isinstance(history, dict) or type(history.get("end")) is not int
                or not 0 < history["end"] <= time.time() + 60 or history["end"] % PEAK_STEP
                or not isinstance(history.get("values"), list) or len(history["values"]) != PEAK_POINTS
                or any(v is not None and (type(v) not in (int, float) or not 0 <= v <= 2**53 - 1)
                       for v in history["values"])):
            raise Problem(400, "无效的 TPS 历史记录")
        result["peak_history"] = {"end": history["end"], "values": history["values"]}
    if "recent_peak" in value:
        peak = value["recent_peak"]
        if (not isinstance(peak, dict) or type(peak.get("tps")) not in (int, float)
                or not 0 <= peak["tps"] <= 2**53 - 1 or type(peak.get("at")) not in (int, float)
                or not since <= peak["at"] <= 253402300799):
            raise Problem(400, "无效的实时最高 TPS")
        result["recent_peak"] = {"tps": peak["tps"], "at": peak["at"]}
    if "api_value_nanos" in value or "api_priced_tokens" in value or "api_speed_nanos" in value:
        nanos, priced = (value.get(key) for key in ("api_value_nanos", "api_priced_tokens"))
        if (type(nanos) is not int or not 0 <= nanos <= 2**53 - 1
                or type(priced) is not int or not 0 <= priced <= tokens or (nanos and not priced)):
            raise Problem(400, "无效的 API 估值")
        result.update(api_value_nanos=nanos, api_priced_tokens=priced)
        if "api_speed_nanos" in value:
            speed = value["api_speed_nanos"]
            if type(speed) is not int or not 0 <= speed <= nanos:
                raise Problem(400, "无效的速度档估值")
            result["api_speed_nanos"] = speed
    return result


def combined_peaks(reports, now):
    histories = [report["peak_history"] for report in reports if "peak_history" in report]
    if not histories:
        return None
    tick = int(now) // PEAK_STEP * PEAK_STEP
    end = min(tick, max(tick - PEAK_STEP, max(h["end"] for h in histories)))
    values = [None] * PEAK_POINTS
    for history in histories:
        shift = (end - history["end"]) // PEAK_STEP
        for i, value in enumerate(history["values"]):
            index = i - shift
            if value is not None and 0 <= index < PEAK_POINTS and (values[index] is None or value > values[index]):
                values[index] = value
    return {"end": end, "step": PEAK_STEP, "values": values}


def codex_task_receipts(value):
    if not isinstance(value, list) or len(value) > RECEIPT_BATCH:
        raise Problem(400, "无效的任务用量回执批次")
    for row in value:
        if (not isinstance(row, list) or len(row) != 4 or
                any(not isinstance(key, str) or not FINGERPRINT.fullmatch(key) for key in row[:2]) or
                type(row[2]) not in (int, float) or not 0 < row[2] <= 253402300799 or
                type(row[3]) is not int or not 0 <= row[3] <= 2**53 - 1):
            raise Problem(400, "无效的任务用量回执")
    return value


def parse_expiry(value):
    if value is None or value == "":
        return None
    if type(value) in (int, float):
        if 0 < value <= 253402300799:
            return float(value)
        raise Problem(400, "订阅到期时间超出有效范围")
    if isinstance(value, str):
        text = value.strip()
        if len(text) <= 64 and "\x00" not in text:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None:
                stamp = parsed.timestamp()
                if 0 < stamp <= 253402300799:
                    return stamp
    raise Problem(400, "订阅到期时间无效，请提供 Unix 时间戳或带时区的 ISO 时间")


def quota_view(row):
    if row is None:
        return {"state": "normal", "reset_cards": 0, "plan_tier": "",
                "subscription_expires_at": None, "banner_message": "", "updated": None}
    return {key: row[key] for key in
            ("state", "reset_cards", "plan_tier", "subscription_expires_at", "banner_message", "updated")}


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
        self.workers = None
        self.workers_at = 0
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(tasks)")}
            for name, definition in (("public_title", "TEXT NOT NULL DEFAULT ''"),
                                     ("machine_id", "TEXT REFERENCES machines(id)"), ("estimate", "INTEGER"),
                                     ("public_steps", "TEXT NOT NULL DEFAULT '[]'"),
                                     ("plan_revision", "INTEGER NOT NULL DEFAULT 0"), ("plan_updated", "REAL"),
                                     ("listed", "INTEGER NOT NULL DEFAULT 1")):
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(machines)")}
            for name, definition in (("mode", "TEXT NOT NULL DEFAULT 'relay'"),
                                     ("hardware", "TEXT NOT NULL DEFAULT '{}'"), ("in_use", "INTEGER"),
                                     ("codex_active_main", "INTEGER"), ("codex_active_subagents", "INTEGER"),
                                     ("codex_usage", "TEXT"), ("codex_usage_sampled", "REAL")):
                if name not in columns:
                    db.execute(f"ALTER TABLE machines ADD COLUMN {name} {definition}")
            db.execute("INSERT OR IGNORE INTO machines(id,label,worker_name) VALUES (?,?,?)",
                       (secrets.token_hex(16), "LA 执行节点", self.target))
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

    def role(self, supplied):
        for role in SUBMIT_ROLES:
            if self.matches(supplied, role):
                return role
        return ""

    def link(self, role):
        page = "manage" if role == "owner" else "new"
        return f"{self.public}/{page}#token={self.token(role)}"

    def progress_link(self, task_id):
        return f"{self.public}/t/{task_id}"

    @staticmethod
    def progress_state(value):
        return "completed" if value == "delivered" else value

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
        return db.execute("""SELECT * FROM files WHERE task_id=? AND ready=1
                             AND update_id IS NULL AND run_id IS NULL ORDER BY created, id""", (task_id,))

    @staticmethod
    def file_info(row):
        return {key: row[key] for key in ("id", "name", "size")}

    def wait(self, task_id, version):
        def changed():
            with self.db() as db:
                return self.task(db, task_id)["version"] != version

        with self.changed:
            return self.changed.wait_for(changed, timeout=20)

    def progress_history(self, db, task_id):
        return [dict(row, state=self.progress_state(row["state"])) for row in db.execute(
            "SELECT id,state,body,created FROM updates WHERE task_id=? AND kind='progress' ORDER BY id DESC",
            (task_id,))]

    @staticmethod
    def task_usage(db, task_id):
        by_session = [dict(row) for row in db.execute("""SELECT tokens,calls FROM task_session_usage
                         WHERE task_id=? ORDER BY first_seen,session""", (task_id,))]
        if not by_session:
            return None
        return {"tokens": sum(row["tokens"] for row in by_session),
                "calls": sum(row["calls"] for row in by_session),
                "sessions": len(by_session), "by_session": by_session}

    def progress(self, task_id):
        with self.db() as db:
            db.execute("BEGIN")
            task = self.task(db, task_id)
            updates = self.progress_history(db, task_id)
            usage = self.task_usage(db, task_id)
            quota = self.get_quota(db)
        latest = updates[0] if updates else None
        state = self.progress_state(task["state"])
        return {"title": task["public_title"] or "任务进度", "state": state,
                "estimate": display_estimate(state, task["estimate"]),
                "updated": max(latest["created"] if latest else task["created"], task["plan_updated"] or 0),
                "steps": json.loads(task["public_steps"]), "plan_revision": task["plan_revision"],
                "updates": updates, "share_url": self.progress_link(task_id), "codex_usage": usage,
                "quota": quota}

    def detail(self, task_id):
        with self.db() as db:
            db.execute("BEGIN")
            task = dict(self.task(db, task_id))
            task["content_revision"] = content_revision(task)
            task["state"] = self.progress_state(task["state"])
            task["estimate"] = display_estimate(task["state"], task["estimate"])
            task["steps"] = json.loads(task.pop("public_steps"))
            machine = db.execute("SELECT label FROM machines WHERE id=?", (task["machine_id"],)).fetchone()
            task["machine_label"] = machine["label"] if machine else None
            task.pop("note")
            task["files"] = [self.file_info(row) for row in self.files_for(db, task_id)]
            task["updates"] = self.progress_history(db, task_id)
            task["codex_usage"] = self.task_usage(db, task_id)
            task["runs"] = [dict(row) for row in db.execute(
                "SELECT * FROM runs WHERE task_id=? ORDER BY created DESC", (task_id,))]
            task["quota"] = self.get_quota(db)
        task["share_url"] = self.progress_link(task_id)
        return task

    def get_quota(self, db=None):
        if db is not None:
            return quota_view(db.execute("SELECT * FROM quota_status WHERE id=1").fetchone())
        with self.db() as conn:
            return quota_view(conn.execute("SELECT * FROM quota_status WHERE id=1").fetchone())

    def quota_usage(self, db):
        sample = db.execute("SELECT sampled,windows FROM quota_usage WHERE id=1").fetchone()
        if not sample:
            return None
        end = sample["sampled"]
        windows = json.loads(sample["windows"])
        history = [(row["sampled"], json.loads(row["windows"])) for row in db.execute(
            "SELECT sampled,windows FROM quota_usage_history WHERE sampled BETWEEN ? AND ? ORDER BY sampled",
            (end - 7200, end))]
        for window in windows:
            if window["reset"] is None:
                continue
            first, previous = None, None
            for stamp, entries in history:
                reading = next((w["used"] for w in entries if w["minutes"] == window["minutes"]
                                and w["reset"] == window["reset"]), None)
                if reading is None:
                    first, previous = None, None
                    continue
                if first is None or reading < previous:
                    first = (stamp, reading)
                previous = reading
            if first is not None and end - first[0] >= 600:
                span = end - first[0]
                consumed = window["used"] - first[1]
                window["trend_seconds"] = span
                if consumed > 0:
                    eta = end + (100 - window["used"]) * span / consumed
                    window["forecast"] = "before_reset" if eta < window["reset"] else "after_reset"
                    if eta < window["reset"]:
                        window["exhausts_at"] = round(eta)
                else:
                    window["forecast"] = "idle"
        return {"sampled": end, "windows": windows}

    def set_quota_usage(self, data):
        sampled, windows = data.get("sampled"), data.get("windows")
        if (type(sampled) is not int or not 0 < sampled <= time.time() + 60
                or not isinstance(windows, list) or not 1 <= len(windows) <= 2):
            raise Problem(400, "无效的额度采样")
        clean = []
        for window in windows:
            if not isinstance(window, dict):
                raise Problem(400, "无效的额度窗口")
            minutes, used, reset = (window.get(key) for key in ("minutes", "used", "reset"))
            if (type(minutes) is not int or not 1 <= minutes <= 525600
                    or type(used) not in (int, float) or not 0 <= used <= 100
                    or (reset is not None and (type(reset) is not int or not 0 < reset <= 253402300799))):
                raise Problem(400, "无效的额度窗口")
            clean.append({"minutes": minutes, "used": used, "reset": reset})
        with self.db() as db:
            encoded = json.dumps(clean)
            db.execute("""INSERT INTO quota_usage VALUES (1,?,?)
                ON CONFLICT(id) DO UPDATE SET sampled=excluded.sampled, windows=excluded.windows
                WHERE excluded.sampled >= quota_usage.sampled""", (sampled, encoded))
            db.execute("INSERT OR REPLACE INTO quota_usage_history VALUES (?,?)", (sampled, encoded))
            db.execute("DELETE FROM quota_usage_history WHERE sampled < ?", (int(time.time()) - 86400,))
        return {"ok": True}

    def set_quota(self, data):
        if not data or not set(data).issubset(QUOTA_FIELDS):
            raise Problem(400, "请提供有效的额度状态字段")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = quota_view(db.execute("SELECT * FROM quota_status WHERE id=1").fetchone())
            state = current["state"]
            if "state" in data:
                state = field(data, "state", 20)
                if state not in QUOTA_STATES:
                    raise Problem(400, "额度状态必须是 normal 或 exhausted")
            reset_cards = current["reset_cards"]
            if "reset_cards" in data:
                cards = data["reset_cards"]
                if type(cards) is not int or not 0 <= cards <= 9999:
                    raise Problem(400, "剩余重置卡必须为 0 到 9999 的整数")
                reset_cards = cards
            plan_tier = current["plan_tier"]
            if "plan_tier" in data:
                plan_tier = field(data, "plan_tier", 64)
                if "\n" in plan_tier or "\r" in plan_tier:
                    raise Problem(400, "订阅档位不能包含换行")
            expires_at = current["subscription_expires_at"]
            if "subscription_expires_at" in data:
                expires_at = parse_expiry(data["subscription_expires_at"])
            banner_message = current["banner_message"]
            if "banner_message" in data:
                banner_message = field(data, "banner_message", 400)
                if "\n" in banner_message or "\r" in banner_message:
                    raise Problem(400, "横幅报错文本不能包含换行")
            now = time.time()
            db.execute("""INSERT INTO quota_status(id,state,reset_cards,plan_tier,subscription_expires_at,banner_message,updated)
                          VALUES (1,?,?,?,?,?,?)
                          ON CONFLICT(id) DO UPDATE SET state=excluded.state,reset_cards=excluded.reset_cards,
                              plan_tier=excluded.plan_tier,subscription_expires_at=excluded.subscription_expires_at,
                              banner_message=excluded.banner_message,updated=excluded.updated""",
                       (state, reset_cards, plan_tier, expires_at, banner_message, now))
            saved = quota_view(db.execute("SELECT * FROM quota_status WHERE id=1").fetchone())
        self.notify()
        return saved

    def upload(self, stream, size, name, scope):
        if (not name or name in (".", "..") or len(name) > 180 or "/" in name or "\\" in name
                or any(ord(c) < 32 or ord(c) == 127 for c in name)):
            raise Problem(400, "附件名无效")
        if size <= 0:
            raise Problem(400, "附件不能为空")
        ident = secrets.token_hex(16)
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
                db.execute("INSERT INTO files(id, name, size, scope, created) VALUES (?, ?, ?, ?, ?)",
                           (ident, name, size, scope, now))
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
        return {"id": ident, "name": name}

    def attach(self, db, ids, scope, task_id):
        for ident in ids:
            row = db.execute("SELECT * FROM files WHERE id=? AND ready=1", (ident,)).fetchone()
            if not row or row["task_id"] is not None or row["scope"] != scope:
                raise Problem(400, "附件已使用或不存在")
            db.execute("UPDATE files SET task_id=? WHERE id=?", (task_id, ident))

    def create(self, data, scope):
        title = field(data, "title", 180)
        public_title = title
        body = field(data, "body", 100_000)
        github = github_link(data)
        ids = file_ids(data)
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
            db.execute("""INSERT INTO tasks(id, title, public_title, body, github, created, updated)
                          VALUES (?, ?, ?, ?, ?, ?, ?)""",
                       (ident, title or "新任务", public_title, body, github, now, now))
            self.attach(db, ids, scope, ident)
        self.notify()
        return {"id": ident, "share_url": self.progress_link(ident)}

    def edit_task(self, task_id, data):
        revision = data.get("revision")
        if (set(data) != {*TASK_CONTENT_FIELDS, "revision"} or not isinstance(revision, str)
                or not re.fullmatch(r"[a-f0-9]{64}", revision)):
            raise Problem(400, "请提交待编辑字段和当前任务内容版本")
        title, public_title, body = (field(data, name, TASK_CONTENT_FIELDS[name])
                                    for name in ("title", "public_title", "body"))
        github = github_link(data)
        if not title:
            raise Problem(400, "请输入管理名称")
        values = (title, public_title, body, github)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            task = self.task(db, task_id)
            if values == tuple(task[name] for name in TASK_CONTENT_FIELDS):
                return
            if revision != content_revision(task):
                raise Problem(409, "任务内容已被修改。请先载入最新内容，再合并你的更改")
            if not (body or github or self.files_for(db, task_id).fetchone()):
                raise Problem(400, "请保留说明、GitHub 链接或任务附件中的至少一项")
            title_changed = public_title != task["public_title"]
            public_updated = time.time() if title_changed else None
            db.execute("""UPDATE tasks SET title=?,public_title=?,body=?,github=?,version=version+1,
                          plan_revision=plan_revision+?,plan_updated=COALESCE(?,plan_updated),
                          updated=COALESCE(?,updated) WHERE id=?""",
                       (*values, int(title_changed), public_updated, public_updated, task_id))
        self.notify()

    def update(self, task_id, data):
        kind = field(data, "kind", 20) or "progress"
        state = field(data, "state", 20)
        body = field(data, "body", 100_000)
        if kind != "progress" or (state and state not in STATES):
            raise Problem(400, "进度类型或状态无效")
        estimate = percentage(data["estimate"]) if "estimate" in data else None
        if file_ids(data) or not (body or state or estimate is not None):
            raise Problem(400, "请选择状态或填写进度")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.task(db, task_id)
            state = state or self.progress_state(previous["state"])
            if state == "completed" and estimate not in (None, 100):
                raise Problem(409, "已完成任务的估算进度为 100%")
            if estimate is None and self.progress_state(previous["state"]) != "completed":
                estimate = previous["estimate"]
            db.execute("UPDATE tasks SET estimate=? WHERE id=?", (estimate, task_id))
            update_id = db.execute(
                "INSERT INTO updates(task_id, kind, state, body, created) VALUES (?,?,?,?,?)",
                (task_id, kind, state, body, time.time())).lastrowid
            self.touch(db, task_id, state, first_line(body))
        self.notify()
        return {"id": update_id}

    def set_plan(self, task_id, data, owner):
        revision = data.get("revision")
        if type(revision) is not int or revision < 0 or not ({"steps", "public_title"} & data.keys()):
            raise Problem(400, "请提供版本和公开名称或步骤")
        if "public_title" in data and not owner:
            raise Problem(403, "公开名称只能由管理端修改")
        title = field(data, "public_title", 180) if "public_title" in data else None
        steps = task_steps(data["steps"]) if "steps" in data else None
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            task = self.task(db, task_id)
            if revision != task["plan_revision"]:
                raise Problem(409, "公开步骤已更新，请先读取最新版本")
            title = title if title is not None else task["public_title"]
            packed = json.dumps(steps, ensure_ascii=False) if steps is not None else task["public_steps"]
            if title == task["public_title"] and packed == task["public_steps"]:
                return {"revision": revision}
            now = time.time()
            db.execute("""UPDATE tasks SET public_title=?,public_steps=?,plan_revision=?,plan_updated=?,updated=?
                          WHERE id=?""", (title, packed, revision + 1, now, now, task_id))
            self.touch(db, task_id)
        self.notify()
        return {"revision": revision + 1}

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

    def refresh_workers(self):
        workers = None
        if self.relay_token:
            try:
                workers = self.relay("/api/workers")["workers"]
            except (OSError, ValueError, KeyError):
                pass
        self.workers = workers
        self.workers_at = time.monotonic()
        return workers

    @staticmethod
    def worker_status(workers, name):
        if workers is None:
            return "unavailable", None
        online = [worker for worker in workers if worker["name"] == name and worker["online"]]
        ready = [worker for worker in online if isinstance(worker.get("caps"), dict)
                 and worker["caps"].get("taskboard_runner") == 1 and worker.get("id")]
        if len(ready) > 1:
            return "conflict", None
        if not ready:
            return ("setup" if online else "offline"), None
        worker = ready[0]
        return ("busy" if worker.get("current_job") else "online"), worker

    def compute(self):
        state, _ = self.worker_status(self.refresh_workers(), self.target)
        return {"target": self.target, "online": state in ("online", "busy"),
                "reachable": state != "unavailable", "busy": state == "busy"}

    def machine_views(self, db, public):
        workers = self.workers if time.monotonic() - self.workers_at <= 15 else None
        busy = {row["target"] for row in db.execute(
            "SELECT DISTINCT target FROM runs WHERE state IN ('submitting','pending','running')")}
        result = []
        for row in db.execute("SELECT * FROM machines ORDER BY label, id"):
            fresh = row["sampled"] is not None and time.time() - row["sampled"] <= 45
            state, _ = self.worker_status(workers, row["worker_name"])
            matching = [worker for worker in workers or [] if worker["name"] == row["worker_name"]]
            relay_online = any(worker["online"] for worker in matching) if workers is not None else None
            relay_busy = any(worker["online"] and worker.get("current_job") for worker in matching)
            if row["mode"] == "reporter":
                state = "reporting" if fresh else "offline"
            elif state == "setup" and relay_busy:
                state = "relay_busy"
            elif state in ("offline", "unavailable") and fresh:
                state = "reporting"
            if state == "online" and row["worker_name"] in busy:
                state = "busy"
            info = {"label": row["label"], "state": state,
                    "hardware": json.loads(row["hardware"]),
                    "relay_online": relay_online, "job_active": relay_busy or row["worker_name"] in busy,
                    "in_use": bool(row["in_use"]) if fresh and row["in_use"] is not None else None,
                    "codex_active_main": row["codex_active_main"] if fresh else None,
                    "codex_active_subagents": row["codex_active_subagents"] if fresh else None,
                    **{key: row[key] if fresh else None for key in ("cpu", "memory", "disk", "sampled")}}
            if not public:
                info.update(id=row["id"], worker_name=row["worker_name"], mode=row["mode"],
                            default=row["worker_name"] == self.target)
            result.append(info)
        return result

    def dashboard(self, public=False, owner=False):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN")
            quota = self.get_quota(db)
            quota_usage = self.quota_usage(db)
            machines = self.machine_views(db, public)
            working_agents = db.execute("SELECT COUNT(*) FROM agent_activity WHERE seen>?",
                                        (now - AGENT_WINDOW,)).fetchone()[0]
            usage_rows = db.execute("""SELECT label,codex_usage,codex_usage_sampled FROM machines
                                      WHERE codex_usage IS NOT NULL
                                      ORDER BY codex_usage_sampled DESC,id""").fetchall()
            tasks = []
            for row in db.execute("""SELECT id,title,public_title,public_steps,state,machine_id,estimate,created,updated,
                usage.tokens AS usage_tokens,usage.calls AS usage_calls,usage.sessions AS usage_sessions,
                (SELECT body FROM updates WHERE task_id=tasks.id AND kind='progress' AND trim(body)<>''
                 ORDER BY id DESC LIMIT 1) AS note
                FROM tasks LEFT JOIN (
                    SELECT task_id,SUM(tokens) AS tokens,SUM(calls) AS calls,COUNT(*) AS sessions
                    FROM task_session_usage GROUP BY task_id
                ) AS usage ON usage.task_id=tasks.id WHERE tasks.listed=1 ORDER BY updated DESC,id"""):
                state = self.progress_state(row["state"])
                task = {"id": row["id"], "title": row["title"] if owner else row["public_title"] or "任务进度",
                        "state": state, "estimate": display_estimate(state, row["estimate"]),
                        "share_url": self.progress_link(row["id"])}
                steps = json.loads(row["public_steps"])
                current = next((step for step in steps if step["state"] == "active"), None)
                upcoming = next((step for step in steps if step["state"] == "pending"), None)
                task.update(step=(current or upcoming) if state != "completed" else None,
                            steps_done=sum(step["state"] == "done" for step in steps),
                            steps_total=len(steps))
                if row["usage_sessions"]:
                    task["codex_usage"] = {"tokens": row["usage_tokens"], "calls": row["usage_calls"],
                                           "sessions": row["usage_sessions"]}
                if public or owner:
                    task["note"] = first_line(row["note"] or "")
                if not public:
                    task["machine_id"] = row["machine_id"]
                tasks.append(task)
        reports = [(device["codex_active_main"], device["codex_active_subagents"]) for device in machines
                   if device["codex_active_main"] is not None and device["codex_active_subagents"] is not None]
        main = sum(total[0] for total in reports) if reports else None
        children = sum(total[1] for total in reports) if reports else None
        result = {"machines": machines, "tasks": tasks, "working_agents": working_agents,
                  "codex_active_main": main, "codex_active_subagents": children,
                  "codex_active_agents": main + children if reports else None, "codex_usage": None,
                  "quota": quota, "quota_usage": quota_usage}
        if usage_rows:
            usage_row = usage_rows[0]
            totals = [json.loads(row["codex_usage"]) for row in usage_rows]
            sampled = usage_row["codex_usage_sampled"]
            calls = sum(usage["calls"] for usage in totals)
            model_counts = Counter()
            model_speeds = {}
            for report in totals:
                for entry in report.get("models", []):
                    model_counts[entry["model"]] += entry["calls"]
                    if "speeds" in entry:
                        model_speeds.setdefault(entry["model"], Counter()).update(entry["speeds"])
            top_models = [{"model": model, "percent": round(100 * count / calls, 3)}
                          for model, count in sorted(model_counts.items(), key=lambda pair: (-pair[1], pair[0]))[:3]]
            for item in top_models:
                name = item["model"]
                if name in model_speeds:
                    speeds = model_speeds[name]
                    item["speeds"] = dict(speeds, unknown=model_counts[name] - sum(speeds.values()))
            priced = [report for report in totals if report.get("api_priced_tokens", 0) > 0]
            peaks = [report["recent_peak"]["tps"] for row, report in zip(usage_rows, totals)
                     if "recent_peak" in report and now - row["codex_usage_sampled"] < CODEX_REPORT_WINDOW
                     and now - PEAK_WINDOW_SECONDS < report["recent_peak"]["at"] <= now]
            result["codex_usage"] = {**{key: totals[0][key] for key in ("top_model", "tps")},
                                     "peak_tps": max(peaks, default=None), "peak_window_seconds": PEAK_WINDOW_SECONDS,
                                     "peak_history": combined_peaks(totals, now),
                                     "label": usage_row["label"], "reporters": len(totals), "top_models": top_models,
                                     "since": min(usage["since"] for usage in totals),
                                     "tokens": sum(usage["tokens"] for usage in totals),
                                     "calls": calls,
                                     "api_value_usd": round(sum(report["api_value_nanos"] for report in priced) / 1e9, 2) if priced else None,
                                     "api_priced_tokens": sum(report["api_priced_tokens"] for report in priced),
                                     "api_speed_usd": round(sum(report.get("api_speed_nanos", 0) for report in priced) / 1e9, 2)
                                     if any("api_speed_nanos" in report for report in priced) else None,
                                     "sampled": sampled, "live": now - sampled < CODEX_REPORT_WINDOW}
        if owner:
            workers = self.workers or []
            result["candidates"] = sorted({worker["name"] for worker in workers
                                          if isinstance(worker.get("name"), str) and WORKER_NAME.fullmatch(worker["name"])})
        return result

    def add_machine(self, data):
        label = field(data, "label", 80)
        name = field(data, "worker_name", 64)
        mode = field(data, "mode", 16) or "relay"
        if not label or not WORKER_NAME.fullmatch(name) or mode not in ("relay", "reporter"):
            raise Problem(400, "请输入显示名称和有效的 Relay 节点名")
        hardware = json.dumps(hardware_info(data.get("hardware", {})), ensure_ascii=False)
        ident = secrets.token_hex(16)
        with self.db() as db:
            try:
                db.execute("INSERT INTO machines(id,label,worker_name,mode,hardware) VALUES (?,?,?,?,?)",
                           (ident, label, name, mode, hardware))
            except sqlite3.IntegrityError:
                raise Problem(409, "这个 Relay 节点已录入") from None
        return {"id": ident}

    def record_task_receipts(self, db, receipts):
        changed = set()
        for fingerprint, session, appeared, tokens in receipts:
            claim = db.execute("""SELECT task_id FROM codex_claims WHERE session=? AND started<=?
                                  ORDER BY started DESC,id DESC LIMIT 1""", (session, appeared)).fetchone()
            if not claim or claim["task_id"] is None:
                continue
            task_id = claim["task_id"]
            if db.execute("INSERT OR IGNORE INTO counted_task_receipts VALUES (?)", (fingerprint,)).rowcount:
                db.execute("""INSERT INTO task_session_usage VALUES (?,?,?,?,1)
                    ON CONFLICT(task_id,session) DO UPDATE SET tokens=tokens+excluded.tokens,calls=calls+1,
                        first_seen=MIN(first_seen,excluded.first_seen)""", (task_id, session, appeared, tokens))
                changed.add(task_id)
        for task_id in changed:
            self.touch(db, task_id)
        return changed

    def telemetry(self, name, token, data):
        if not self.matches(token, "telemetry", name):
            raise Problem(401, "设备凭证无效")
        values = [percentage(data[key]) if data.get(key) is not None else None for key in ("cpu", "memory", "disk")]
        in_use = data.get("in_use")
        if in_use is not None and type(in_use) is not bool:
            raise Problem(400, "使用状态必须是布尔值")
        main, children = [data.get(key) for key in ("codex_active_main", "codex_active_subagents")]
        if any(count is not None and (type(count) is not int or not 0 <= count <= 2**31 - 1)
               for count in (main, children)):
            raise Problem(400, "活跃 Codex 代理数量必须是非负整数")
        hardware = json.dumps(hardware_info(data["hardware"]), ensure_ascii=False) if "hardware" in data else None
        usage = data.get("codex_usage")
        usage = codex_usage_info(usage) if usage is not None else None
        receipts = codex_task_receipts(data.get("codex_task_receipts", []))
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if usage:
                machine = db.execute("SELECT codex_usage FROM machines WHERE worker_name=?", (name,)).fetchone()
                if machine and machine["codex_usage"]:
                    previous = json.loads(machine["codex_usage"])
                    if usage["since"] < previous["since"] or (usage["since"] == previous["since"] and
                            any(usage[key] < previous[key] for key in ("tokens", "calls"))):
                        usage = None
                    elif (not usage["models"] and usage["since"] == previous["since"]
                          and usage["calls"] == previous["calls"]):
                        usage["models"] = previous.get("models", [])
                    if (usage and usage["since"] == previous["since"] and
                            previous.get("api_priced_tokens", 0) > usage.get("api_priced_tokens", 0)):
                        for key in ("api_value_nanos", "api_priced_tokens", "api_speed_nanos"):
                            if key in previous:
                                usage[key] = previous[key]
                            else:
                                usage.pop(key, None)
                    elif (usage and usage["since"] == previous["since"] and "api_speed_nanos" in previous
                          and "api_speed_nanos" not in usage and "api_value_nanos" in usage):
                        usage["api_speed_nanos"] = previous["api_speed_nanos"]
                        usage["api_value_nanos"] += previous["api_speed_nanos"]
            updated = db.execute("""UPDATE machines SET cpu=?,memory=?,disk=?,sampled=?,in_use=?,
                                      hardware=COALESCE(?,hardware),codex_active_main=?,codex_active_subagents=?,
                                      codex_usage=COALESCE(?,codex_usage),codex_usage_sampled=COALESCE(?,codex_usage_sampled)
                                      WHERE worker_name=?""",
                                 (*values, now, in_use, hardware, main, children,
                                  json.dumps(usage) if usage else None, now if usage else None, name))
            if not updated.rowcount:
                raise Problem(404, "设备未录入")
            changed = self.record_task_receipts(db, receipts)
        if changed:
            self.notify()
        return {"ok": True, **({"task_receipts_accepted": True} if receipts else {})}

    def heartbeat(self, data):
        name = field(data, "agent", 100)
        active = data.get("active", True)
        if not name or type(active) is not bool:
            raise Problem(400, "请填写 Agent 标识和有效的活动状态")
        now = time.time()
        with self.db() as db:
            db.execute("DELETE FROM agent_activity WHERE seen<=? OR name=?", (now - AGENT_WINDOW, name))
            if active:
                db.execute("INSERT INTO agent_activity(name,seen) VALUES (?,?)", (name, now))
        return {"ok": True, "expires_in": AGENT_WINDOW}

    def bind(self, task_id, data):
        ident = data.get("machine_id")
        session = data.get("codex_session")
        if "machine_id" not in data or (ident is not None and (not isinstance(ident, str) or not KEY.fullmatch(ident))):
            raise Problem(400, "请提供设备 ID，解绑时传 null")
        if session is not None and (not isinstance(session, str) or not FINGERPRINT.fullmatch(session)):
            raise Problem(400, "无效的 Codex 会话标识")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            task = self.task(db, task_id)
            changed = task["machine_id"] != ident
            if changed:
                if db.execute("""SELECT 1 FROM runs WHERE task_id=?
                                  AND state IN ('submitting','pending','running')""", (task_id,)).fetchone():
                    raise Problem(409, "任务运行结束后才能切换设备")
                if ident is not None and not db.execute("SELECT 1 FROM machines WHERE id=?", (ident,)).fetchone():
                    raise Problem(404, "找不到录入的设备")
                db.execute("UPDATE tasks SET machine_id=? WHERE id=?", (ident, task_id))
                self.touch(db, task_id)
            if session:
                latest = db.execute("""SELECT task_id FROM codex_claims WHERE session=?
                                       ORDER BY started DESC,id DESC LIMIT 1""", (session,)).fetchone()
                previous = latest["task_id"] if latest else None
                if ident is not None and previous != task_id:
                    db.execute("INSERT INTO codex_claims(session,started,task_id) VALUES (?,?,?)",
                               (session, time.time(), task_id))
                elif ident is None and previous == task_id:
                    db.execute("INSERT INTO codex_claims(session,started,task_id) VALUES (?,?,NULL)",
                               (session, time.time()))
        if changed:
            self.notify()
        return {"task_id": task_id, "machine_id": ident}

    def start(self, task_id, data):
        command = field(data, "command", 6000)
        timeout = data.get("timeout", 300)
        if not command or type(timeout) is not int or not 5 <= timeout <= 3600:
            raise Problem(400, "请填写命令和 5 到 3600 秒的运行时限")
        workers = self.refresh_workers()
        run_id = secrets.token_hex(16)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            task = self.task(db, task_id)
            machine = db.execute("SELECT worker_name,mode FROM machines WHERE id=?", (task["machine_id"],)).fetchone()
            if machine and machine["mode"] == "reporter":
                raise Problem(409, "这台设备当前用于状态上报")
            target = machine["worker_name"] if machine else self.target
            state, worker = self.worker_status(workers, target)
            if not worker:
                raise Problem(409, "所选设备暂不可运行，请检查 Relay 在线状态和运行环境")
            if state == "busy" or db.execute("""SELECT 1 FROM runs WHERE (task_id=? OR target=?)
                              AND state IN ('submitting','pending','running')""", (task_id, target)).fetchone():
                raise Problem(409, "设备或任务正在运行")
            db.execute("""INSERT INTO runs(id, task_id, target, command, timeout, created, state)
                          VALUES (?,?,?,?,?,?,'submitting')""",
                       (run_id, task_id, target, command, timeout, time.time()))
            self.touch(db, task_id)
        self.notify()
        try:
            relay_id = self.relay("/api/jobs", {
                "command": ["/usr/bin/python3", self.worker], "shell": False,
                "target": worker["id"], "label": f"taskboard/{run_id}", "timeout": timeout + 300,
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
                if time.monotonic() - self.workers_at >= 5:
                    self.refresh_workers()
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

    def attachment(self, task_id, file_id):
        board = self.server.board
        with board.db() as db:
            row = db.execute("""SELECT * FROM files WHERE id=? AND task_id=? AND ready=1
                                AND update_id IS NULL AND run_id IS NULL""",
                             (file_id, task_id)).fetchone()
        if not row:
            raise Problem(404, "找不到这份附件")
        return row

    def download(self, task_id, file_id):
        row = self.attachment(task_id, file_id)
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
        if get and (path in ([""], ["new"], ["all"], ["manage"], ["manage", "all"]) or
                    (len(path) == 2 and path[0] in ("t", "manage") and KEY.fullmatch(path[1]))):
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
            return self.download(task_id, file_id)
        if len(path) < 2 or path[0] != "api":
            raise Problem(404, "找不到页面")
        route = path[1]
        task_id = path[2] if route == "tasks" and len(path) >= 3 and KEY.fullmatch(path[2]) else ""
        if get and route == "progress" and len(path) == 3 and KEY.fullmatch(path[2]):
            return self.reply(200, board.progress(path[2]))
        if get and path[1:] == ["dashboard"]:
            return self.reply(200, board.dashboard(public=True))
        if get and path[1:] == ["quota"]:
            return self.reply(200, board.get_quota())
        if not get and route == "telemetry" and len(path) == 3 and WORKER_NAME.fullmatch(path[2]):
            return self.reply(200, board.telemetry(path[2], token, self.data()))
        role = board.role(token)
        if route == "runs" and 3 <= len(path) <= 5 and KEY.fullmatch(path[2]):
            run = board.execution(token, path[2])
            if get and len(path) == 3:
                return self.reply(200, board.manifest(run))
            if get and len(path) == 5 and path[3] == "files" and KEY.fullmatch(path[4]):
                return self.download(run["task_id"], path[4])
            raise Problem(404, "找不到运行接口")
        if not role:
            raise Problem(401, "请打开带访问令牌的任务链接")
        owner = role == "owner"
        scheduling = role in ("owner", "agent")
        if get and path[1:] == ["session"]:
            return self.reply(200, {"role": role, **({"invite_url": board.link("invite")} if owner else {})})
        if get and path[1:] == ["compute"] and owner:
            return self.reply(200, board.compute())
        if get and path[1:] == ["scheduler"] and scheduling:
            return self.reply(200, board.dashboard(owner=owner))
        if not get and path[1:] == ["machines"] and owner:
            return self.reply(201, board.add_machine(self.data()))
        if get and route == "machines" and len(path) == 4 and path[3] == "telemetry" and owner:
            with board.db() as db:
                machine = db.execute("SELECT worker_name FROM machines WHERE id=?", (path[2],)).fetchone()
            if not machine:
                raise Problem(404, "找不到录入的设备")
            return self.reply(200, {"token": board.token("telemetry", machine["worker_name"])})
        if not get and path[1:] == ["agents", "heartbeat"] and scheduling:
            return self.reply(200, board.heartbeat(self.data()))
        if not get and path[1:] == ["quota"] and scheduling:
            return self.reply(200, board.set_quota(self.data()))
        if not get and path[1:] == ["quota", "usage"] and scheduling:
            return self.reply(200, board.set_quota_usage(self.data()))
        if not get and path[1:] == ["uploads"] and role in SUBMIT_ROLES:
            return self.reply(201, board.upload(self.rfile, self.length(), qs.get("name", [""])[0], role))
        if path[1:] == ["tasks"]:
            if get and owner:
                with board.db() as db:
                    tasks = [dict(row, state=board.progress_state(row["state"]), note=first_line(row["note"] or ""))
                             for row in db.execute("""SELECT id,title,state,created,updated,
                               (SELECT body FROM updates WHERE task_id=tasks.id AND kind='progress' AND trim(body)<>''
                                ORDER BY id DESC LIMIT 1) AS note
                               FROM tasks WHERE listed=1 ORDER BY updated DESC, id""")]
                return self.reply(200, {"tasks": tasks})
            if not get and role in SUBMIT_ROLES:
                return self.reply(201, board.create(self.data(), role))
        if task_id and scheduling and not get:
            if path[3:] == ["plan"]:
                return self.reply(200, board.set_plan(task_id, self.data(), owner))
            if path[3:] == ["machine"]:
                return self.reply(200, board.bind(task_id, self.data()))
            if path[3:] == ["estimate"]:
                value = percentage(self.data().get("estimate"))
                return self.reply(201, board.update(task_id, {"estimate": value}))
        if task_id and owner:
            if not get and path[3:] == ["listing"]:
                listed = self.data().get("listed")
                if type(listed) is not bool:
                    raise Problem(400, "请指定是否展示任务")
                with board.db() as db:
                    if not db.execute("UPDATE tasks SET listed=? WHERE id=?", (listed, task_id)).rowcount:
                        raise Problem(404, "找不到这条任务")
                return self.reply(200, {"listed": listed})
            if get and len(path) == 3:
                after = qs.get("after", [""])[0]
                if re.fullmatch(r"[0-9]{1,15}", after) and not board.wait(task_id, int(after)):
                    return self.reply(204)
                return self.reply(200, board.detail(task_id))
            if not get and path[3:] == ["edit"]:
                board.edit_task(task_id, self.data())
                return self.reply(200, board.detail(task_id))
            if get and len(path) == 5 and path[3] == "files" and KEY.fullmatch(path[4]):
                return self.download(task_id, path[4])
            if get and len(path) == 6 and path[3] == "files" and KEY.fullmatch(path[4]) and path[5] == "link":
                file_id = path[4]
                self.attachment(task_id, file_id)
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
