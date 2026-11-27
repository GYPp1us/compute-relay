"""Stage a task board run and execute it inside a disposable Docker container."""
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode
from urllib.request import Request, urlopen


CONFIG = Path("/etc/compute-relay-taskboard/worker.json")
RUNS = Path("/var/lib/compute-relay-taskboard-worker/runs")
INSTALLED_WORKER = "/opt/compute-relay-taskboard/current/taskboard/worker.py"
CONTAINER_USER = 65534
MAX_FILE = 64 * 1024 * 1024
MAX_INPUT = 128 * 1024 * 1024
MAX_EXPANDED = 192 * 1024 * 1024


def board_request(url, token, path="", data=None, size=None):
    headers = {"Authorization": f"Bearer {token}"}
    if size is not None:
        headers.update({"Content-Length": str(size), "Content-Type": "application/octet-stream"})
    return urlopen(Request(url + path, data=data, headers=headers), timeout=30)


def expand_zip(archive, target, remaining):
    with zipfile.ZipFile(archive) as source:
        items = source.infolist()
        size = sum(info.file_size for info in items)
        if len(items) > 4096 or size > remaining:
            raise ValueError("The ZIP exceeds the worker's extraction limits")
        target.mkdir(exist_ok=True)
        for info in items:
            relative = PurePosixPath(info.filename)
            mode = info.external_attr >> 16
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                    or "\\" in info.filename or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("The ZIP contains an unsafe path or file type")
            destination = target.joinpath(*relative.parts)
            if info.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with source.open(info) as src, destination.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 256 * 1024)
                if mode & 0o111:
                    destination.chmod(0o755)
    return remaining - size


def stage(work, manifest, url, token):
    project, inputs, results = (work / name for name in ("project", "inputs", "results"))
    for directory in (project, inputs, results):
        directory.mkdir()
    if manifest["body"]:
        (work / "TASK.md").write_text(manifest["body"], encoding="utf-8")
    if manifest["github"]:
        (work / "GITHUB.txt").write_text(manifest["github"] + "\n", encoding="utf-8")
    files = manifest["files"]
    if sum(item["size"] for item in files) > MAX_INPUT:
        raise ValueError("Worker inputs exceed 128 MiB")
    archives = [item for item in files if item["name"].lower().endswith(".zip")]
    remaining = MAX_EXPANDED
    for index, item in enumerate(files, start=1):
        name, ident = item["name"], item["id"]
        if (not re.fullmatch(r"[a-f0-9]{32}", ident) or name in ("", ".", "..")
                or Path(name).name != name):
            raise ValueError("Invalid input file")
        destination = inputs / name
        if destination.exists():
            destination = inputs / f"{index}-{name}"
        with board_request(url, token, "/files/" + ident) as src, destination.open("xb") as dst:
            if int(src.headers["Content-Length"]) != item["size"]:
                raise ValueError("Input file size changed")
            shutil.copyfileobj(src, dst, 256 * 1024)
        if destination.suffix.lower() == ".zip":
            extracted = project if len(archives) == 1 else project / f"{index}-{destination.stem}"
            remaining = expand_zip(destination, extracted, remaining)
    os.chown(work, CONTAINER_USER, CONTAINER_USER)
    for child in work.rglob("*"):
        os.chown(child, CONTAINER_USER, CONTAINER_USER, follow_symlinks=False)


def docker(args, **kwargs):
    return subprocess.run(["/usr/bin/docker", *args], **kwargs)


def stream_output(stream):
    remaining = 64 * 1024
    truncated = False
    while block := stream.read1(8192):
        if remaining:
            sys.stdout.buffer.write(block[:remaining])
            sys.stdout.buffer.flush()
        if len(block) > remaining and not truncated:
            print("\n[log truncated at 64 KiB]", flush=True)
            truncated = True
        remaining = max(0, remaining - len(block))


def container(image, name, work, command, timeout):
    cmd = [
        "/usr/bin/docker", "run", "--rm", "--name", name, "--pull", "never", "--init",
        "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", f"{CONTAINER_USER}:{CONTAINER_USER}", "--cpus", "1", "--memory", "512m",
        "--memory-swap", "512m", "--pids-limit", "128", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--mount", f"type=bind,src={work},dst=/work", "--workdir", "/work/project",
        "--env", "HOME=/tmp", "--env", "PYTHONUNBUFFERED=1", "--entrypoint", "/bin/sh",
        image, "-lc", command,
    ]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        reader = threading.Thread(target=stream_output, args=(proc.stdout,), daemon=True)
        reader.start()
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"Stopped after {timeout}s", flush=True)
            code = 124
        finally:
            if proc.poll() is None:
                docker(["rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
                proc.kill()
                proc.wait(timeout=5)
            reader.join(timeout=5)
    return code


def collect(path, url, token):
    try:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        count = 0
        for name in sorted(os.listdir(directory)):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if count >= 12 or not 0 < info.st_size <= MAX_FILE:
                raise ValueError("Results must contain at most 12 files of 1 byte to 64 MiB each")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as data, board_request(
                    url, token, "/files?" + urlencode({"name": name}), data, info.st_size) as result:
                json.load(result)
            print(f"Staged result: {name}", flush=True)
            count += 1
    finally:
        os.close(directory)


def run_container():
    ident, token = json.loads(sys.stdin.buffer.read(512))
    if not re.fullmatch(r"[a-f0-9]{32}", ident) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("Invalid run credentials")
    cfg = json.loads(CONFIG.read_text())
    url = cfg["board_url"].rstrip("/") + "/api/runs/" + ident
    with board_request(url, token) as response:
        manifest = json.load(response)
    with tempfile.TemporaryDirectory(prefix=ident[:12] + "-", dir=RUNS) as folder:
        work = Path(folder) / "work"
        work.mkdir()
        name = "compute-taskboard-" + Path(folder).name
        subprocess.run(["/usr/bin/mount", "-t", "tmpfs", "-o", "size=512m,nosuid,nodev,mode=0755",
                        "tmpfs", str(work)], check=True, timeout=10)
        try:
            stage(work, manifest, url, token)
            code = container(cfg["image"], name, work, manifest["command"], manifest["timeout"])
            collect(work / "results", url, token)
            return code
        finally:
            docker(["rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
            subprocess.run(["/usr/bin/umount", str(work)], check=True, timeout=10)


def stop(_signal, _frame):
    raise SystemExit(143)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--container"] and os.geteuid() == 0:
            signal.signal(signal.SIGTERM, stop)
            sys.exit(run_container())
        payload = json.dumps([os.environ["TASKBOARD_RUN_ID"], os.environ["TASKBOARD_RUN_TOKEN"]]).encode()
        process = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/python3", INSTALLED_WORKER, "--container"],
                                 input=payload)
        sys.exit(process.returncode)
    except Exception as exc:
        print(f"Task worker: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
