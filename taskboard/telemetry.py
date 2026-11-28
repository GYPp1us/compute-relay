"""Report aggregate Linux device utilization to the task board."""
import json
import os
import shutil
import time
from pathlib import Path
from urllib.request import Request, urlopen


def cpu_ticks():
    with Path("/proc/stat").open() as stream:
        fields = [int(value) for value in stream.readline().split()[1:9]]
    return sum(fields), fields[3] + fields[4]


def memory_used():
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in ("MemTotal", "MemAvailable"):
            values[name] = int(value.split()[0])
    return round(100 * (1 - values["MemAvailable"] / values["MemTotal"]))


def report_forever():
    endpoint = os.environ["TASKBOARD_TELEMETRY_URL"]
    headers = {"Authorization": "Bearer " + os.environ["TASKBOARD_TELEMETRY_TOKEN"],
               "Content-Type": "application/json"}
    previous = None
    while True:
        try:
            ticks = cpu_ticks()
            cpu = None
            if previous and ticks[0] > previous[0]:
                cpu = round(100 * (1 - (ticks[1] - previous[1]) / (ticks[0] - previous[0])))
                cpu = max(0, min(100, cpu))
            previous = ticks
            disk = shutil.disk_usage("/")
            report = json.dumps({"cpu": cpu, "memory": memory_used(),
                                 "disk": round(100 * disk.used / disk.total)}).encode()
            with urlopen(Request(endpoint, data=report, headers=headers), timeout=5):
                pass
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(10)
