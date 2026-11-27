"""Register board tasks from an Agent: python -m taskboard.client register --help."""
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


def post(base, token, route, payload, size, mime):
    connection_type = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(base.hostname, base.port, timeout=90, blocksize=CHUNK)
    try:
        connection.request("POST", base.path + "/api/" + route, body=payload, headers={
            "Authorization": "Bearer " + token,
            "Content-Length": str(size),
            "Content-Type": mime,
        })
        response = connection.getresponse()
        try:
            result = json.loads(response.read(64 * 1024))
        except (ValueError, UnicodeError):
            raise ValueError(f"Board returned HTTP {response.status}") from None
        if not isinstance(result, dict) or response.status != 201:
            error = result.get("error") if isinstance(result, dict) else None
            raise ValueError(error or f"Board returned HTTP {response.status}")
        return result
    finally:
        connection.close()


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Task board URL (defaults to the access file or TASKBOARD_URL)")
    parser.add_argument("--access-file", type=Path,
                        default=Path(os.environ.get("TASKBOARD_ACCESS_FILE", DEFAULT_ACCESS)))
    command = parser.add_subparsers(dest="command", required=True).add_parser("register", help="Create a task")
    command.add_argument("--title", default="")
    markdown = command.add_mutually_exclusive_group()
    markdown.add_argument("--markdown")
    markdown.add_argument("--markdown-file", help="UTF-8 Markdown file or - for standard input")
    command.add_argument("--github", default="", help="GitHub PR or issue URL")
    command.add_argument("--file", type=Path, action="append", default=[], help="Attachment (repeatable)")
    args = parser.parse_args()
    try:
        print(json.dumps(register(args)))
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(1, f"Task board: {exc}\n")


if __name__ == "__main__":
    main()
