"""Read the signed-in Codex account's rate limits and publish a task board sample."""
import argparse
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from logging.handlers import RotatingFileHandler
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from .client import DEFAULT_ACCESS, json_post, settings
from .codex_usage import comparable_path, timestamp


def codex_executable():
    command = shutil.which("codex")
    if command:
        return command
    directory = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI/Codex/bin"
    candidates = list(directory.glob("*/codex.exe"))
    if not candidates:
        raise FileNotFoundError("Codex CLI unavailable")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def read_limits(proxy=None):
    env = None
    if proxy:
        url = urlsplit(proxy)
        if (url.scheme not in ("http", "https") or url.hostname not in ("localhost", "127.0.0.1", "::1")
                or url.username or url.password or url.query or url.fragment or url.path not in ("", "/")):
            raise ValueError("Expected the user's local HTTP proxy")
        env = {**os.environ, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy}
    with subprocess.Popen([codex_executable(), "app-server", "--stdio"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", env=env,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        timeout = threading.Timer(40, process.kill)
        timeout.start()
        try:
            def send(message):
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()

            def read(request_id):
                for line in process.stdout:
                    response = json.loads(line)
                    if response.get("id") == request_id:
                        if "error" in response:
                            code = response["error"].get("code")
                            raise RuntimeError(f"Codex request {request_id} failed (RPC {code if type(code) is int else 'unknown'})")
                        return response["result"]
                raise RuntimeError("Codex closed the account connection")

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "compute_relay_taskboard", "version": "1"}}})
            read(1)
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read", "params": {}})
            return read(2)
        finally:
            timeout.cancel()
            process.stdin.close()
            try:
                process.wait(3)
            except subprocess.TimeoutExpired:
                process.kill()


def quota_windows(result):
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    if limits.get("limitId") not in (None, "codex"):
        raise ValueError("Codex account window unavailable")
    windows = [{"minutes": row.get("windowDurationMins"), "used": row["usedPercent"], "reset": row.get("resetsAt")}
               for row in (limits.get("primary"), limits.get("secondary"))
               if isinstance(row, dict) and row.get("usedPercent") is not None and row.get("windowDurationMins")]
    if not windows:
        raise ValueError("No account usage sample available")
    return windows


def recent_quota_receipt(home, max_age, now=None):
    """Read a recent Codex window reported by a rollout owned by the current account."""
    now = time.time() if now is None else now
    try:
        auth = json.loads((home / "auth.json").read_text(encoding="utf-8-sig"))
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        account = tokens.get("account_id") if isinstance(tokens, dict) else None
        if not isinstance(account, str) or not account:
            return None
        roots = {comparable_path((home / name).resolve()) for name in ("sessions", "archived_sessions")}
        with closing(sqlite3.connect((home / "state_5.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("SELECT rollout_path FROM threads WHERE rollout_path IS NOT NULL "
                              "ORDER BY updated_at DESC LIMIT 32").fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return None
    latest = None
    for (filename,) in rows:
        try:
            path = Path(filename).resolve()
            if path.suffix != ".jsonl" or roots.isdisjoint(comparable_path(path).parents):
                continue
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if stat.st_mtime < now - max_age:
                    continue
                meta = json.loads(stream.readline(1024 * 1024))
                if (not isinstance(meta, dict) or meta.get("type") != "session_meta"
                        or not isinstance(meta.get("payload"), dict) or meta["payload"].get("creator_account_id") != account):
                    continue
                offset = max(0, stat.st_size - 256 * 1024)
                stream.seek(offset)
                if offset:
                    stream.readline(256 * 1024)
                lines = stream.read(256 * 1024).splitlines()
        except (OSError, ValueError, KeyError):
            continue
        for raw in reversed(lines):
            if b'"token_count"' not in raw[:192] or b'"rate_limits"' not in raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
                continue
            observed = timestamp(event.get("timestamp"))
            payload = event["payload"]
            if (observed is None or not now - max_age <= observed <= now or event.get("type") != "event_msg"
                    or payload.get("type") != "token_count"):
                continue
            limits = payload.get("rate_limits") or {}
            if not isinstance(limits, dict) or limits.get("limit_id") != "codex" or not limits.get("primary"):
                continue
            windows = []
            for row in (limits["primary"], limits.get("secondary")):
                if row is None:
                    continue
                if not isinstance(row, dict):
                    break
                used, minutes, reset = (row.get(k) for k in ("used_percent", "window_minutes", "resets_at"))
                if (type(used) not in (int, float) or not 0 <= used <= 100 or type(minutes) is not int or minutes <= 0
                        or (reset is not None and (type(reset) is not int or reset <= now))):
                    break
                windows.append({"minutes": minutes, "used": used, "reset": reset})
            else:
                if latest is None or observed > latest[0]:
                    latest = (observed, windows)
                break
    return (int(latest[0]), latest[1]) if latest else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--access-file", type=Path, default=DEFAULT_ACCESS)
    parser.add_argument("--url")
    parser.add_argument("--codex-proxy", help="Local HTTP proxy used by the Codex account connection")
    parser.add_argument("--log-file", type=Path, help="Write a bounded local log of sampling outcomes")
    args = parser.parse_args()
    log = logging.getLogger("taskboard.quota")
    if args.log_file:
        handler = RotatingFileHandler(args.log_file, maxBytes=65536, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    stage = "configuration"
    start = time.monotonic()
    try:
        base, token = settings(args)
        stage = "recent-receipt"
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        receipt = recent_quota_receipt(home, 30)
        if receipt:
            sampled, windows = receipt
            source = "receipt"
        else:
            stage = "account"
            try:
                result = read_limits(args.codex_proxy)
            except (OSError, RuntimeError, ValueError):
                receipt = recent_quota_receipt(home, 90)
                if not receipt:
                    raise
                sampled, windows = receipt
                source = "receipt-after-rpc-failure"
            else:
                stage = "quota-windows"
                windows = quota_windows(result)
                sampled, source = int(time.time()), "account"
        stage = "publish"
        json_post(base, token, "quota/usage", {"sampled": sampled, "windows": windows})
        log.info("published source=%s sample=%d elapsed=%.1fs", source, sampled, time.monotonic() - start)
    except Exception as error:
        reason = str(error) if stage == "account" and type(error) is RuntimeError else type(error).__name__
        log.error("failed stage=%s error=%s errno=%s elapsed=%.1fs",
                  stage, reason, getattr(error, "errno", None), time.monotonic() - start)
        raise


if __name__ == "__main__":
    main()
