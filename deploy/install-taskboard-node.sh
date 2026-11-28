#!/usr/bin/env bash
set -euo pipefail

[[ $EUID == 0 && $# -ge 1 ]] || { echo "Usage: sudo bash deploy/install-taskboard-node.sh WORKER_NAME [IMAGE]" >&2; exit 1; }
name=$1
image=python:3.12-slim
if [[ $# -ge 2 ]]; then image=$2; fi
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || { echo "Invalid Relay node name" >&2; exit 1; }
src=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
app=/opt/compute-relay-taskboard
cfg=/etc/compute-relay-taskboard
state=/var/lib/compute-relay-taskboard-worker
site=https://folio-protocol.arcol.site
[[ ! -e "$cfg/board.env" ]] || { echo "Use the LA installer on the board host" >&2; exit 1; }
docker image inspect "$image" >/dev/null
read -r -s -p "Relay worker token: " worker_token; echo
read -r -s -p "Board telemetry token: " telemetry_token; echo
[[ $worker_token =~ ^[A-Za-z0-9_-]{16,256}$ && $telemetry_token =~ ^[a-f0-9]{64}$ ]] ||
    { echo "Invalid credential format" >&2; exit 1; }

getent passwd compute-task-worker >/dev/null ||
    useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin compute-task-worker
install -d -m 0755 "$app" "$app/releases"
install -d -m 0700 "$cfg" "$state" "$state/runs"
stage=$(mktemp -d "$app/releases/node.XXXXXXXX")
install -m 0644 "$src/agent.py" "$stage/"
cp -r -- "$src/taskboard" "$stage/"
chmod 0755 "$stage"
install -m 0644 "$src/deploy/compute-relay-taskboard-worker.service" /etc/systemd/system/
rule=$(mktemp)
printf '%s\n' 'compute-task-worker ALL=(root) NOPASSWD: /usr/bin/python3 /opt/compute-relay-taskboard/current/taskboard/worker.py --container' > "$rule"
visudo -cf "$rule"
install -m 0440 "$rule" /etc/sudoers.d/compute-relay-taskboard
rm -- "$rule"

(
    umask 077
    printf '%s\n' "RELAY_SERVER=$site" "RELAY_WORKER_NAME=$name" "RELAY_WORKER_TOKEN=$worker_token" \
        'RELAY_TASKBOARD_RUNNER=1' "TASKBOARD_TELEMETRY_URL=$site/tasks/api/telemetry/$name" \
        "TASKBOARD_TELEMETRY_TOKEN=$telemetry_token" > "$cfg/worker.env.new"
    python3 -c 'import json,sys; print(json.dumps({"board_url": sys.argv[1], "image": sys.argv[2]}))' \
        "$site/tasks" "$image" > "$cfg/worker.json.new"
    mv -Tf -- "$cfg/worker.env.new" "$cfg/worker.env"
    mv -Tf -- "$cfg/worker.json.new" "$cfg/worker.json"
)
ln -sfn -- "$stage" "$app/.next"
mv -Tf -- "$app/.next" "$app/current"
systemctl daemon-reload
systemctl enable compute-relay-taskboard-worker.service
systemctl restart compute-relay-taskboard-worker.service
