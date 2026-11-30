"""Register tasks and update their scheduling from an Agent."""
import argparse
import http.client
import json
import os
import re
import stat
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlsplit

if __package__:
    from .codex_usage import session_fingerprint
else:
    from codex_usage import session_fingerprint


DEFAULT_URL = "https://folio-protocol.arcol.site/tasks"
DEFAULT_ACCESS = Path(__file__).resolve().parents[2] / "compute-relay-access.html"
CHUNK = 256 * 1024


class AccessFile(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.values = {}
        self.feed(path.read_text(encoding="utf-8-sig"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        fields = dict(attrs)
        if fields.get("name") in ("taskboard-url", "taskboard-agent-token"):
            self.values[fields["name"]] = fields.get("content") or ""


def settings(args):
    token = os.environ.get("TASKBOARD_AGENT_TOKEN", "").strip()
    url = args.url or os.environ.get("TASKBOARD_URL")
    if token:
        url = url or DEFAULT_URL
    else:
        access = AccessFile(args.access_file).values
        token = access.get("taskboard-agent-token", "")
        access_url = access.get("taskboard-url", "").rstrip("/")
        if url and url.rstrip("/") != access_url:
            raise ValueError("Set TASKBOARD_AGENT_TOKEN explicitly to use another board")
        url = access_url
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("Use the updated access file or set TASKBOARD_AGENT_TOKEN")

    base = urlsplit(url.rstrip("/"))
    if (base.scheme not in ("http", "https") or not base.hostname or base.username or base.password
            or base.query or base.fragment or not base.path):
        raise ValueError("Use the task board URL, such as " + DEFAULT_URL)
    if base.scheme == "http" and base.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("HTTPS is required for a remote board")
    return base, token


def request(base, token, route, payload=None, size=0, mime="application/json", expected=200):
    connection_type = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(base.hostname, base.port, timeout=90, blocksize=CHUNK)
    try:
        headers = {"Authorization": "Bearer " + token}
        if payload is not None:
            headers.update({"Content-Length": str(size), "Content-Type": mime})
        connection.request("GET" if payload is None else "POST", base.path + "/api/" + route, body=payload, headers=headers)
        response = connection.getresponse()
        try:
            result = json.load(response)
        except (ValueError, UnicodeError):
            raise ValueError(f"Board returned HTTP {response.status}") from None
        if not isinstance(result, dict) or response.status != expected:
            error = result.get("error") if isinstance(result, dict) else None
            raise ValueError(error or f"Board returned HTTP {response.status}")
        return result
    finally:
        connection.close()


def post(base, token, route, payload, size, mime):
    return request(base, token, route, payload, size, mime, expected=201)


def json_post(base, token, route, data, expected=200):
    payload = json.dumps(data).encode()
    return request(base, token, route, payload, len(payload), expected=expected)

def chunks(source, remaining):
    while remaining:
        block = source.read(min(remaining, CHUNK))
        if not block:
            raise ValueError("An attachment changed during upload")
        yield block
        remaining -= len(block)


def upload(base, token, path):
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise ValueError(f"Attachment must be a nonempty file: {path}")
        result = post(base, token, "uploads?" + urlencode({"name": path.name}),
                      chunks(source, info.st_size), info.st_size, "application/octet-stream")
        return result["id"]


def register(args):
    body = args.markdown or ""
    if args.markdown_file == "-":
        body = sys.stdin.read()
    elif args.markdown_file:
        body = Path(args.markdown_file).read_text(encoding="utf-8-sig")
    if not (body.strip() or args.github or args.file):
        raise ValueError("Provide Markdown, a GitHub PR or issue URL, or an attachment")
    for path in args.file:
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Attachment must be a nonempty file: {path}")
    base, token = settings(args)
    files = [upload(base, token, path) for path in args.file]
    payload = json.dumps({"title": args.title, "body": body, "github": args.github, "files": files}).encode()
    return post(base, token, "tasks", payload, len(payload), "application/json")


def task_key(value):
    ident = urlsplit(value).path.rstrip("/").rsplit("/", 1)[-1]
    if not re.fullmatch(r"[a-f0-9]{32}", ident):
        raise ValueError("Provide a task ID or its progress URL")
    return ident


def schedule(args):
    base, token = settings(args)
    if args.command == "schedule":
        return request(base, token, "scheduler")
    if args.command == "heartbeat":
        return json_post(base, token, "agents/heartbeat", {"agent": args.agent, "active": not args.stop})
    if args.command == "quota":
        payload = {}
        if args.state is not None:
            payload["state"] = args.state
        if args.reset_cards is not None:
            payload["reset_cards"] = args.reset_cards
        if args.plan_tier is not None:
            payload["plan_tier"] = args.plan_tier
        if args.clear_expires:
            payload["subscription_expires_at"] = None
        elif args.expires is not None:
            payload["subscription_expires_at"] = args.expires
        if args.message is not None:
            payload["banner_message"] = args.message
        return json_post(base, token, "quota", payload) if payload else request(base, token, "quota")
    ident = task_key(args.task)
    task = "tasks/" + ident
    if args.command == "steps":
        plan = request(base, token, "progress/" + ident)
        if not args.file:
            return {"revision": plan["plan_revision"], "steps": plan["steps"]}
        steps = json.loads(args.file.read_text(encoding="utf-8-sig"))
        return json_post(base, token, task + "/plan", {"revision": plan["plan_revision"], "steps": steps})
    if args.command == "estimate":
        return json_post(base, token, task + "/estimate", {"estimate": args.percent}, expected=201)
    machine_id = None
    if args.command == "bind":
        machines = request(base, token, "scheduler")["machines"]
        ids = [m["id"] for m in machines if args.machine in (m["id"], m["worker_name"], m["label"])]
        if len(ids) != 1:
            raise ValueError("Provide a unique device name or ID from schedule")
        machine_id = ids[0]
    binding = {"machine_id": machine_id}
    session = session_fingerprint(os.environ.get("CODEX_THREAD_ID"))
    if session:
        binding["codex_session"] = session
    return json_post(base, token, task + "/machine", binding)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Task board URL (defaults to the access file or TASKBOARD_URL)")
    parser.add_argument("--access-file", type=Path,
                        default=Path(os.environ.get("TASKBOARD_ACCESS_FILE", DEFAULT_ACCESS)))
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("register", help="Create a task")
    command.add_argument("--title", default="")
    markdown = command.add_mutually_exclusive_group()
    markdown.add_argument("--markdown")
    markdown.add_argument("--markdown-file", help="UTF-8 Markdown file or - for standard input")
    command.add_argument("--github", default="", help="GitHub PR or issue URL")
    command.add_argument("--file", type=Path, action="append", default=[], help="Attachment (repeatable)")
    sub.add_parser("schedule", help="Read machines, task IDs and assignments")
    bind = sub.add_parser("bind", help="Bind a machine to a task")
    bind.add_argument("task")
    bind.add_argument("machine")
    sub.add_parser("unbind", help="Clear a task's explicit assignment").add_argument("task")
    estimate = sub.add_parser("estimate", help="Set the estimated percentage for a task")
    estimate.add_argument("task")
    estimate.add_argument("percent", type=int)
    steps = sub.add_parser("steps", help="Read or replace a task's public steps")
    steps.add_argument("task")
    steps.add_argument("--file", type=Path, help="JSON array of steps, ordered as shown publicly")
    heartbeat = sub.add_parser("heartbeat", help="Report a working Agent identity")
    heartbeat.add_argument("agent")
    heartbeat.add_argument("--stop", action="store_true", help="Stop reporting work for this identity")
    quota = sub.add_parser("quota", help="Read or update the board quota exhaustion banner and metadata")
    quota.add_argument("--state", choices=("normal", "exhausted"), help="Board quota state")
    quota.add_argument("--reset-cards", type=int, help="Remaining reset card count")
    quota.add_argument("--plan-tier", help="Current subscription tier label")
    expires = quota.add_mutually_exclusive_group()
    expires.add_argument("--expires", help="Subscription expiry timestamp (ISO-8601 with timezone, e.g. 2026-11-30T23:45:31+08:00)")
    expires.add_argument("--clear-expires", action="store_true", help="Clear the subscription expiry timestamp")
    quota.add_argument("--message", help="Custom console banner message (empty string uses default)")
    args = parser.parse_args()
    try:
        print(json.dumps(register(args) if args.command == "register" else schedule(args)))
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(1, f"Task board: {exc}\n")


if __name__ == "__main__":
    main()
