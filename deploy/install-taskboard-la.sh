#!/usr/bin/env bash
# Deploy the task board alongside the existing coordinator on LA.
set -euo pipefail

[[ $EUID == 0 ]] || { echo "Run this installer with sudo." >&2; exit 1; }
[[ $# -ge 1 ]] || { echo "Usage: sudo bash deploy/install-taskboard-la.sh REVISION [WORKER_IMAGE]" >&2; exit 1; }
revision=$1
image=python:3.12-slim
if [[ $# -ge 2 ]]; then image=$2; fi
[[ $revision =~ ^[0-9a-f]{7,40}$ ]] || { echo "Invalid revision" >&2; exit 1; }
src=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
app=/opt/compute-relay-taskboard
config=/etc/compute-relay-taskboard
state=/var/lib/compute-relay-taskboard
worker_state=/var/lib/compute-relay-taskboard-worker
site=/etc/nginx/sites-available/folio-protocol.arcol.site.conf
relay_tokens=/opt/compute-relay/shared/relay-tokens.json

test -f "$site"
test -r "$relay_tokens"
docker image inspect "$image" >/dev/null
curl --fail --silent --show-error http://127.0.0.1:8787/healthz >/dev/null

getent passwd compute-taskboard >/dev/null ||
    useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin compute-taskboard
getent passwd compute-task-worker >/dev/null ||
    useradd --system --user-group --home-dir "$worker_state" --shell /usr/sbin/nologin compute-task-worker
install -d -m 0755 "$app" "$app/releases"
install -d -m 0700 "$config" "$worker_state" "$worker_state/runs"
install -d -m 0750 -o compute-taskboard -g compute-taskboard "$state"

python3 - "$config" "$relay_tokens" "$state" "$image" <<'PY'
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from pathlib import Path

config, tokens, state, image = sys.argv[1:]
root = Path(config)
secret = root / "secret"
if not secret.exists():
    with os.fdopen(os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(secrets.token_hex(32) + "\n")

def write(name, text):
    dest = root / name
    tmp = root / (name + ".new")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(text)
    tmp.replace(dest)

keys = json.loads(Path(tokens).read_text())
if any(not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", keys[k]) for k in ("admin", "worker")):
    raise SystemExit("Relay credentials have an unexpected format")

write("board.env", "\n".join([
    f"TASKBOARD_DATA={state}",
    "TASKBOARD_PUBLIC_URL=https://folio-protocol.arcol.site/tasks",
    "TASKBOARD_RELAY_URL=http://127.0.0.1:8787",
    f"TASKBOARD_SECRET={secret.read_text().strip()}",
    f"TASKBOARD_RELAY_ADMIN={keys['admin']}",
    "TASKBOARD_TARGET=taskboard-la",
]) + "\n")
write("worker.env", "\n".join([
    "RELAY_SERVER=http://127.0.0.1:8787",
    "RELAY_WORKER_NAME=taskboard-la",
    "RELAY_TASKBOARD_RUNNER=1",
    "TASKBOARD_TELEMETRY_URL=http://127.0.0.1:8790/tasks/api/telemetry/taskboard-la",
    "TASKBOARD_TELEMETRY_TOKEN=" + hmac.new(secret.read_text().strip().encode(), b"telemetry:taskboard-la",
                                            hashlib.sha256).hexdigest(),
    f"RELAY_WORKER_TOKEN={keys['worker']}",
]) + "\n")
write("worker.json", json.dumps({
    "board_url": "http://127.0.0.1:8790/tasks",
    "image": image,
}) + "\n")
PY

release="$app/releases/$revision"
if [[ ! -d "$release" ]]; then
    stage=$(mktemp -d "$app/releases/.stage.XXXXXX")
    install -m 0644 "$src/agent.py" "$stage/"
    cp -r -- "$src/taskboard" "$src/deploy" "$stage/"
    chmod 0755 "$stage"
    mv -T -- "$stage" "$release"
fi
install -m 0644 "$src/deploy/compute-relay-taskboard.service" /etc/systemd/system/
install -m 0644 "$src/deploy/compute-relay-taskboard-worker.service" /etc/systemd/system/

rule=$(mktemp)
printf '%s\n' 'compute-task-worker ALL=(root) NOPASSWD: /usr/bin/python3 /opt/compute-relay-taskboard/current/taskboard/worker.py --container' > "$rule"
visudo -cf "$rule"
install -m 0440 "$rule" /etc/sudoers.d/compute-relay-taskboard
rm -- "$rule"

previous=$(readlink "$app/current" || true)
set_release() {
    ln -sfn -- "$1" "$app/.next"
    mv -Tf -- "$app/.next" "$app/current"
}
set_release "$release"
systemctl daemon-reload
if ! {
    systemctl restart compute-relay-taskboard.service &&
    curl --fail --silent --show-error --retry 6 --retry-connrefused --retry-delay 1 \
        http://127.0.0.1:8790/tasks/healthz >/dev/null &&
    systemctl restart compute-relay-taskboard-worker.service
}; then
    if [[ -n "$previous" ]]; then
        set_release "$previous"
        systemctl restart compute-relay-taskboard.service compute-relay-taskboard-worker.service
    fi
    exit 1
fi
systemctl enable compute-relay-taskboard.service compute-relay-taskboard-worker.service

backup=$(mktemp)
cp -p -- "$site" "$backup"
install -m 0644 "$src/deploy/compute-relay-taskboard.nginx" /etc/nginx/snippets/compute-relay-taskboard.conf
python3 - "$site" <<'PY'
import sys
from pathlib import Path

site = Path(sys.argv[1])
text = site.read_text()
include = "    include /etc/nginx/snippets/compute-relay-taskboard.conf;\n"
anchor = "    location = /ui {"
if include not in text:
    if text.count(anchor) != 1:
        raise SystemExit("Unable to find the coordinator's HTTPS location")
    site.write_text(text.replace(anchor, include + "\n" + anchor, 1))
PY
if ! nginx -t || ! systemctl reload nginx; then
    cp -p -- "$backup" "$site"
    rm -- "$backup"
    exit 1
fi
rm -- "$backup"
printf '%s\n' 'Task board available at https://folio-protocol.arcol.site/tasks/'
