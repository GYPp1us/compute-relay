"""Read the signed-in Codex account's rate limits and publish a task board sample."""
import argparse
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .client import DEFAULT_ACCESS, json_post, settings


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
                            raise RuntimeError("Codex account request failed")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--access-file", type=Path, default=DEFAULT_ACCESS)
    parser.add_argument("--url")
    parser.add_argument("--codex-proxy", help="Local HTTP proxy used by the Codex account connection")
    args = parser.parse_args()
    base, token = settings(args)
    windows = quota_windows(read_limits(args.codex_proxy))
    json_post(base, token, "quota/usage", {"sampled": int(time.time()), "windows": windows})


if __name__ == "__main__":
    main()
