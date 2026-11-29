"""Report aggregate device utilization and specs to the task board."""
import argparse
import csv
import ctypes
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def cpu_ticks():
    if os.name == "nt":
        from ctypes.wintypes import FILETIME

        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("Windows CPU counters unavailable")
        ticks = [(field.dwHighDateTime << 32) + field.dwLowDateTime for field in (idle, kernel, user)]
        return ticks[1] + ticks[2], ticks[0]
    with Path("/proc/stat").open() as stream:
        fields = [int(value) for value in stream.readline().split()[1:9]]
    return sum(fields), fields[3] + fields[4]


def memory_stats():
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        *[(field, ctypes.c_uint64) for field in ("total", "available", "page_total", "page_available",
                                                               "virtual_total", "virtual_available", "extended")]]

        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("Windows memory counters unavailable")
        return status.total, status.available

    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in ("MemTotal", "MemAvailable"):
            values[name] = int(value.split()[0]) * 1024
    return values["MemTotal"], values["MemAvailable"]


def recent_input():
    if os.name != "nt":
        return None

    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("time", ctypes.c_uint32)]

    status = LastInput(size=ctypes.sizeof(LastInput))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(status)):
        return None
    elapsed = (ctypes.windll.kernel32.GetTickCount() - status.time) & 0xffffffff
    return elapsed <= 300_000


def gpu_specs():
    try:
        query = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    if query.returncode:
        return []
    result = []
    for row in csv.reader(query.stdout.splitlines(), skipinitialspace=True):
        if len(row) == 2 and row[0].strip():
            amount = row[1].strip()
            result.append({"name": row[0].strip()[:120],
                           "vram_bytes": int(amount) * 1024 * 1024 if amount.isascii() and amount.isdecimal() else None})
    return result


def report_forever(endpoint=None, token=None, codex_home=None, usage_meter=None):
    endpoint = endpoint or os.environ["TASKBOARD_TELEMETRY_URL"]
    token = token or os.environ["TASKBOARD_TELEMETRY_TOKEN"]
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1")):
        raise ValueError("Device telemetry requires HTTPS or the local service")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    specs = {"vcpu": os.cpu_count(), "gpus": gpu_specs()}
    disk_path = Path(os.environ.get("SystemRoot", "C:/Windows")).anchor if os.name == "nt" else "/"
    previous = None
    last_report = -float("inf")
    last_count = None
    last_usage = None
    counter = None
    if codex_home:
        if __package__:
            from .codex_activity import active_agents
        else:
            from codex_activity import active_agents
        counter = active_agents
    while True:
        try:
            count = counter(codex_home) if counter else None
            task_receipts = []
            try:
                usage = usage_meter.refresh() if usage_meter else None
                if usage_meter:
                    task_receipts = usage_meter.pending_task_receipts()
            except (OSError, sqlite3.Error):
                usage = None
            now = time.monotonic()
            if not task_receipts and count == last_count and usage == last_usage and now - last_report < 10:
                time.sleep(2)
                continue
            ticks = cpu_ticks()
            cpu = None
            if previous and ticks[0] > previous[0]:
                cpu = round(100 * (1 - (ticks[1] - previous[1]) / (ticks[0] - previous[0])))
                cpu = max(0, min(100, cpu))
            previous = ticks
            disk = shutil.disk_usage(disk_path)
            ram, ram_available = memory_stats()
            main, children = count if count is not None else (None, None)
            report = json.dumps({"cpu": cpu, "memory": round(100 * (1 - ram_available / ram)),
                                 "disk": round(100 * disk.used / disk.total),
                                 "hardware": {**specs, "ram_bytes": ram}, "in_use": recent_input(),
                                 "codex_active_main": main, "codex_active_subagents": children,
                                 "codex_usage": usage, "codex_task_receipts": task_receipts}).encode()
            with urlopen(Request(endpoint, data=report, headers=headers), timeout=5) as response:
                if task_receipts and json.load(response).get("task_receipts_accepted"):
                    usage_meter.acknowledge_task_receipts(task_receipts)
            last_report, last_count, last_usage = now, count, usage
        except (OSError, ValueError, KeyError, sqlite3.Error):
            pass
        time.sleep(2 if counter else 10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    config_path = parser.parse_args().config
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    codex_home = config.get("codex_home")
    usage_meter = None
    if codex_home and "codex_usage_since" in config:
        if __package__:
            from .codex_usage import UsageMeter
        else:
            from codex_usage import UsageMeter
        usage_meter = UsageMeter(codex_home, config_path.with_name("codex-usage.sqlite3"), config["codex_usage_since"])
    report_forever(config["endpoint"], config["token"], codex_home, usage_meter)


if __name__ == "__main__":
    main()
