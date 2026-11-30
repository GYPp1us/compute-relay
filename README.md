# compute-relay

## Task board in this fork

**交给你了** is a task intake and progress board at [folio-protocol.arcol.site/tasks](https://folio-protocol.arcol.site/tasks/). Friends use an invitation link to submit Markdown, a package such as a ZIP, or a GitHub PR/Issue. Submissions return a public progress link. The owner uses a separate management page to read submissions, update progress and run compute jobs.

The board stores tasks in SQLite and submitted files on disk. The public progress page shows the explicit public title, state and progress entries. Submission content, attachments and worker logs are available to the owner in management.

Open a task in management and choose **编辑任务** to change its management name, public name, Markdown description or GitHub PR/Issue link.

The public dashboard also shows estimated task percentages, device utilization and the count of Agents reporting work in the last two minutes. The owner enters device display names and exact Relay node names on the management dashboard. Authorized Agents can bind a recorded machine to a task. An unbound task uses the default LA node. Binding selects the next run's target. It can be changed after an active run finishes.

The public task page shows its ordered steps. The dashboard highlights the first active or pending step and counts completed steps. Owners can edit the public title and steps on the management page. An Agent can read and update steps.

### Add a machine

Enter its name on the management dashboard. On a Linux machine you own or administer, install Docker, pull the desired image and run the following command from this checkout. Use the same Relay node name entered on the dashboard.

~~~sh
sudo docker pull python:3.12-slim
sudo bash deploy/install-taskboard-node.sh build-linux
~~~

The installer asks for the Relay worker token and the device's telemetry token. Get the worker token from the Relay administrator's enrollment screen and copy the telemetry token from the device card in the management dashboard. The scheduler matches the enrolled worker by exact name, and the public dashboard shows only the device's display name, state and reported CPU, memory and disk usage.

For a status-only node, select the reporting mode when adding the machine. Run `python -m taskboard.telemetry --config node.json` on the machine with a private JSON config containing `endpoint` set to `https://folio-protocol.arcol.site/tasks/api/telemetry/<node-name>` and `token` set to that device's telemetry token. This reporter runs without Relay credentials. It uploads aggregate load, logical CPU count, RAM, NVIDIA GPU information when available, and on Windows a boolean indicating keyboard or mouse activity in the last five minutes.

To publish local Windows Codex activity, add `codex_home` to the reporter's private JSON configuration and keep `codex_activity.py` beside `telemetry.py`. The reporter reads local Codex turn and child-relation metadata, checks for live writer locks, and sends only the main and descendant counts over HTTPS. The dashboard adds the counts and shows the breakdown. It refreshes every 20 seconds and displays the countdown to the next update. If a future Codex version removes the expected local metadata, the board falls back to the Agent heartbeat metric.

Set `codex_usage_since` to a Unix timestamp in the same configuration to publish cumulative Codex usage. Keep `codex_usage.py` beside the reporter and its `codex-usage.sqlite3` ledger across restarts. The public dashboard displays aggregate tokens and calls, the three most-used models as shares of all calls with usage receipts, and cumulative output tokens per second. TPS divides sampled output tokens by total eligible time between consecutive receipts for the same turn and model. Intervals with missing receipts, interruptions, or unconfirmed tool completion are skipped. A confirmed tool return starts the interval after the tool finishes. Conversation content and raw response identifiers stay on the device.

In each Codex chat, run `python -m taskboard.client bind TASK_ID DEVICE` to record the start of its claim. The service attributes each model receipt to the task claimed by the parent chat at the time of the receipt, including nested agents. A later bind changes attribution going forward. Task cards show aggregate usage, and task details show anonymous totals by claim session. To attribute usage, the reporter sends token counts, receipt times, and hashed receipt and session identifiers. The dashboard adds the reported cumulative tokens and calls from each device, including unclaimed usage. An explicit reporter reset starts a new window for that device's dashboard totals.

### Run on LA

The installer uses the existing coordinator at `127.0.0.1:8787`, its token file, the existing Nginx site, and a locally available Docker image.

~~~sh
sudo docker pull python:3.12-slim
sudo bash deploy/install-taskboard-la.sh "$(git rev-parse --short=12 HEAD)"
sudo python3 deploy/taskboard-links.py > taskboard-access.html
~~~

Save the access file outside the checkout. It contains links for the owner, friends and Agents. Friend and Agent tokens allow submissions and uploads. The owner token grants access to all tasks and to the dedicated worker. Token links stay valid while the board secret is in use.

### Agent API

Register a task from the checkout with:

~~~sh
python -m taskboard.client register --title "Review this change" --github "https://github.com/example/project/pull/42"
python -m taskboard.client register --title "Build the project" --markdown-file README.md --file package.zip
~~~

The command reads the Agent token from `compute-relay-access.html` alongside the checkout, or from the file passed with `--access-file`. Agents on other machines can use `TASKBOARD_AGENT_TOKEN`. The command prints the new task ID and public progress link. New tasks start in the waiting state.

~~~sh
python -m taskboard.client schedule
python -m taskboard.client bind TASK_ID build-linux
python -m taskboard.client estimate TASK_ID 45
python -m taskboard.client steps TASK_ID --file steps.json
python -m taskboard.client heartbeat my-work-session
python -m taskboard.client quota --state exhausted --reset-cards 1 --plan-tier "Pro 20x" --expires "2026-11-30T23:45:31+08:00"
~~~

The steps file is an ordered JSON array, for example `[{"label":"Review inputs","state":"done"},{"label":"Run checks","state":"active"}]`. Step states are `pending`, `active` and `done`. Call `steps TASK_ID` to read the public plan.

Report the same Agent identity while working to renew its two-minute presence. Use `heartbeat my-work-session --stop` when finished. The `unbind TASK_ID` command returns a task to the default node.

Use `https://folio-protocol.arcol.site/tasks/api` as the base. Send `Authorization: Bearer <token>` on submission and management requests. Write actions accept JSON except for raw attachment uploads.

| Method and path | Purpose |
| --- | --- |
| `GET /tasks` | List tasks (owner token) |
| `POST /tasks` | Submit `{"title":"", "body":"Markdown", "github":"", "files":[]}` (Agent, invite or owner). Supply any of body, GitHub URL or file IDs. |
| `GET /progress/{id}` | Read public progress for one task. |
| `GET /dashboard` | Read public task cards, device load and active Agent count. |
| `GET /scheduler` | Read registered machines and task assignments (owner or Agent). |
| `POST /machines` | Add a device using `{"label":"Build Linux", "worker_name":"build-linux"}` (owner). |
| `POST /tasks/{id}/machine` | Bind by `{"machine_id":"id"}` or clear with `null` as the field value (owner or Agent). |
| `POST /tasks/{id}/estimate` | Set `{"estimate":45}` (owner or Agent). |
| `POST /tasks/{id}/plan` | Save ordered public steps with `{"revision":1,"steps":[...]}` (owner or Agent). Read the current revision from `GET /progress/{id}`. The owner can also set `public_title`. |
| `POST /agents/heartbeat` | Report `{"agent":"my-work-session"}` or add `"active":false` to stop (owner or Agent). |
| `GET /quota` | Read the public quota state, reset cards, plan tier and subscription expiry. |
| `POST /quota` | Update manual quota state `{"state":"exhausted","reset_cards":1,"plan_tier":"Pro 20x","subscription_expires_at":"2026-11-30T23:45:31+08:00"}` (owner or Agent). |
| `GET /tasks/{id}` | Read the task inputs, progress and runs (owner). Add `?after={version}` to wait up to 20 seconds for a change. |
| `POST /tasks/{id}/edit` | Save `title`, `public_title`, `body` and `github` (owner). Send the current `content_revision` as `revision`. A concurrent content edit returns HTTP 409. |
| `POST /uploads?name=package.zip` | Stream a raw file with `Content-Length` (Agent, invite or owner), returning its file ID. Attachments share the board's 1 GiB total storage budget. |
| `GET /tasks/{id}/files/{file_id}` | Read an input attachment (owner). |
| `GET /tasks/{id}/files/{file_id}/link` | Get a short-lived URL for an input attachment (owner). |
| `POST /tasks/{id}/inputs` | Attach uploaded files using `{"files":["file_id"]}` (owner). Use this to stage a GitHub checkout as a ZIP if needed. |
| `POST /tasks/{id}/updates` | Publish progress `{"state":"working","body":"Running tests"}` (owner). |
| `GET /compute` | Check whether the configured worker is online (owner). |
| `POST /tasks/{id}/runs` | Send `{"command":"python build.py","timeout":300}` to the dedicated worker (owner). Read run status and logs from the task's `runs`. |

Progress states are `waiting`, `working`, `reply` and `completed`. They can be set in any order.

The LA worker starts a disposable container without outbound networking. It expands a single ZIP into `/work/project`, the default working directory, and keeps raw attachments in `/work/inputs`. Multiple ZIPs get separate directories inside `/work/project`. Task Markdown is available in `/work/TASK.md`, and the GitHub reference in `/work/GITHUB.txt` when supplied. The first worker uses a Python image and is limited to one CPU, 512 MiB RAM and 128 MiB combined input files per run. The installer accepts another locally available image as its second argument. Use an image that provides a POSIX shell.

Commands are started by the owner or a trusted Agent. They receive the task input files inside the container. The worker's relay and task board credentials stay outside that container. When the relay's in-memory job record is lost, the board keeps its history and shows the run as awaiting verification.

For local development, set `TASKBOARD_SECRET` to a random value of at least 32 characters and run `python -m taskboard.server`. Visit `http://127.0.0.1:8790/tasks/`. The local owner token is HMAC-SHA256 using that secret and the string `owner:` as the message, encoded as lowercase hex.

---

A tiny self-hosted **distributed compute task runner**. Run one coordinator on a
host with a public domain; enroll worker machines **you own or are authorized to
manage** (your own boxes, friends' HPC rigs they've agreed to lend). Workers pull
jobs and run them — GPU scripts, batches of Android emulators, long simulations —
and stream output back to you.

It runs three kinds of work:

- **one-shot jobs** — run a command, stream its text output, get the exit code.
- **sessions** — a long-lived PTY-backed process on a chosen worker (e.g. an
  `adb shell` or an interactive debugger) that you feed input to and read output
  from. **Stateful across commands**, which is what APK joint-debugging needs.
- **artifacts** — binary files pulled back from a worker: screenshots, screen
  recordings, logs. Uploaded in chunks, so large recordings are fine.

Think "a minimal self-hosted CI-runner pool," not magic. It is:

- **Single-file, zero-dependency** — pure Python 3.8+ standard library on both ends.
- **One-command deploy** on the server, **one-line enroll** on each worker.
- **NAT-friendly** — workers only make outbound HTTPS requests (long-poll); no
  inbound ports on the worker side.
- **Authenticated** — a worker token to join the pool, a separate admin token to
  submit jobs. It is never an open relay.
- **Transparent** — the agent prints the coordinator it connects to and every
  command it runs. No stealth, no persistence tricks, no self-propagation.

> **Use it only on machines you own or have explicit permission to run on.** By
> design the agent executes the commands the coordinator sends it, so only point
> a worker at a coordinator you control, and only hand the worker token to people
> whose machines you're authorized to enroll.

## Architecture

```
  you ──(admin token)──▶ ┌─────────────┐ ◀──(worker token, outbound long-poll)── worker A
   client.py             │ coordinator │ ◀───────────────────────────────────────  worker B
                         │  server.py  │ ◀───────────────────────────────────────  worker C
                         └─────────────┘
```

- `server.py` — the coordinator. Holds the job queue and worker registry in
  memory, serves the worker bootstrap, and exposes the admin API.
- `agent.py` — the worker. Registers, long-polls for jobs, runs them, streams
  output back. Reconnects with backoff.
- `client.py` — your CLI to submit jobs and inspect workers/results.
- `ui.html` — the web dashboard, served by the coordinator at `/ui`.
- `install.sh` — the worker bootstrap the coordinator serves at `/install.sh`.

## 1. Deploy the coordinator (server side)

On your public host:

```sh
git clone <this-repo> compute-relay && cd compute-relay
python3 server.py
```

That's it. It listens on `0.0.0.0:8787` and prints a generated **worker token**
and **admin token** (persisted to `relay-tokens.json`, so restarts keep them).
To set them yourself instead:

```sh
RELAY_WORKER_TOKEN=... RELAY_ADMIN_TOKEN=... RELAY_PORT=8787 python3 server.py
```

Put it behind your domain with TLS. Any reverse proxy works; e.g. Caddy gives
you HTTPS in two lines:

```
relay.example.com {
    reverse_proxy 127.0.0.1:8787
}
```

Server environment variables:

| var | default | meaning |
|-----|---------|---------|
| `RELAY_HOST` | `0.0.0.0` | bind address |
| `RELAY_PORT` / `PORT` | `8787` | bind port |
| `RELAY_WORKER_TOKEN` | generated | token workers use to join |
| `RELAY_ADMIN_TOKEN` | generated | token you use to submit jobs |
| `RELAY_TOKENS_FILE` | `./relay-tokens.json` | where generated tokens persist |
| `RELAY_PUBLIC_URL` | `http://127.0.0.1:<port>` | base URL used in the printed dashboard link |
| `RELAY_UI_LINK_TTL` | `600` | seconds a one-time dashboard sign-in link stays valid |
| `RELAY_UI_SESSION_TTL` | `604800` | seconds a dashboard session cookie stays valid |

## 2. Enroll a worker (node side)

One line on each machine you want to lend to the pool:

```sh
curl -fsSL https://relay.example.com/install.sh \
  | RELAY_SERVER=https://relay.example.com RELAY_WORKER_TOKEN=YOUR_WORKER_TOKEN sh
```

It downloads `agent.py` into `~/.compute-relay` and runs it in the foreground,
logging what it does. To run it as a managed service instead, see
[`deploy/compute-relay-worker.service`](deploy/compute-relay-worker.service).

The dashboard's **Enroll a worker** card builds this command for you, with the
worker token already filled in, and offers a Linux/macOS/Windows switch plus a
ready-made service snippet (systemd user unit, launchd agent, or a logon
scheduled task). It reads the token from `GET /api/enroll`, which is admin-only
and never returns the admin token.

Worker environment variables: `RELAY_SERVER`, `RELAY_WORKER_TOKEN`,
`RELAY_WORKER_NAME` (default: hostname), `RELAY_DIR` (default: `~/.compute-relay`).

## 3. Submit jobs (your machine)

```sh
export RELAY_SERVER=https://relay.example.com
export RELAY_ADMIN_TOKEN=YOUR_ADMIN_TOKEN

python3 client.py workers                      # see who's online + their GPUs
python3 client.py run "nvidia-smi"             # run + stream output live
python3 client.py run --target gpu-box "python train.py --epochs 50"
python3 client.py submit "./long_batch.sh"     # fire-and-forget, prints a job id
python3 client.py status <job_id>              # check it later
python3 client.py jobs                          # recent jobs
```

Useful flags on `run`/`submit`:

- `--target <name|id>` pin the job to a specific worker (else any eligible one runs it)
- `--cwd <path>` working directory on the worker
- `--timeout <seconds>` kill the job (and its whole process tree) after N seconds
- `--env K=V` (repeatable) extra environment variables
- `--artifact <path>` (repeatable) a file on the worker to upload back after the job
- `--no-shell` exec the argv directly instead of through a shell
- `--label <text>` a human label for the job

### Web dashboard

The coordinator also serves a browser dashboard at **`/ui`**. There is no
login form: you open it from a **one-time sign-in link**, which the browser
trades for a session cookie. `server.py` prints a link at startup; mint a
fresh one any time with:

```sh
python3 client.py ui          # prints https://relay.example.com/ui#login=...
python3 client.py ui --open   # ...and opens it in your browser
```

From the dashboard you can:

- **Workers**: who's online or busy, their platform, CPUs and GPUs, plus the
  enroll one-liner for new machines.
- **Jobs**: submit commands (target, timeout, env, cwd, file uploads, binary
  stdout), watch output stream live, filter and search history, and re-run a
  job with edits.
- **Sessions**: open a PTY session on a worker and drive it from a terminal
  pane, with line history, `^C`, `^D` and Tab.
- **Artifacts**: pull files, take screenshots, and preview images, video and
  text inline or download them.

How sign-in works:

- A link works **once** and expires after 10 minutes (`RELAY_UI_LINK_TTL`).
  Its token sits in the URL fragment (`#login=...`), which browsers never send
  to the server. That keeps it out of proxy access logs and `Referer` headers,
  and the page removes it from the address bar as soon as it loads.
- The page swaps the token for a random session id held in an `HttpOnly`,
  `SameSite=Strict` cookie, marked `Secure` when your proxy sends
  `X-Forwarded-Proto: https`. Page scripts can't read it, and the admin token
  itself never reaches the browser.
- Sessions last 7 days (`RELAY_UI_SESSION_TTL`) and end when you sign out or
  the coordinator restarts (they're held in memory, like everything else).
- A cookie only authenticates requests that also carry an `X-Relay-UI` header.
  Cross-site forms can't set that header, which blocks CSRF. Bearer-token auth
  for the CLI and workers is unchanged.

It's a single static file (`ui.html`) with no build step and no external
requests. The coordinator serves it with a strict Content-Security-Policy (the
page's script pinned by hash, same-origin requests only), so text reported by
workers can only ever be displayed, never executed.

## 4. Stateful sessions (interactive debugging)

A **session** is a long-lived PTY-backed process on a specific worker. Input you
send and output you read persist across calls, so it behaves like a real
terminal on that machine — ideal for `adb shell` or a debugger during APK
bring-up.

```sh
# open + attach in one step (type into it, Ctrl-D detaches, Ctrl-C closes)
python3 client.py session shell --target pixel-host --cmd "adb shell"

# or script it without a live terminal:
SID=$(python3 client.py session open --target pixel-host --cmd "adb shell")
python3 client.py session send $SID "getprop ro.product.model"
python3 client.py session send $SID "input tap 540 1200"
python3 client.py session list
python3 client.py session close $SID
```

Note: because tools like `adb` are clients of a persistent daemon, even plain
one-shot jobs targeting the same node (`run --target pixel-host "adb shell ..."`)
hit the same running emulator. A session adds a single stateful shell you drive
incrementally (shell variables, `cd`, a REPL, an interactive debugger).

## 5. Screenshots, recordings, and file pulls

Binary feedback comes back as **artifacts**:

```sh
# capture a screenshot (command's stdout is the PNG)
python3 client.py screenshot --target pixel-host --out shot.png

# record the device screen for 10s and pull the mp4 back
python3 client.py record --target pixel-host --seconds 10 --out demo.mp4

# pull any file off a worker
python3 client.py pull --target pixel-host --out trace.bin /sdcard/trace.bin

# capture arbitrary binary stdout from any command
python3 client.py run --target node --binary-out out.bin "my-tool --emit-binary"

python3 client.py artifacts                 # list what's been collected
python3 client.py fetch <artifact_id> --out file.bin
```

`screenshot` defaults its capture command to `adb exec-out screencap -p`; pass
`--cmd` to override for a different device/tool. `record` uses
`adb shell screenrecord`. Both are thin conveniences over the generic
binary-stdout and pull mechanisms, so non-adb workflows work too. Artifacts are
uploaded in chunks and held in memory on the coordinator (cap set by
`RELAY_MAX_ARTIFACT_BYTES`, default 512 MB). list

## HTTP API

All `/api/*` endpoints require `Authorization: Bearer <token>` (worker or admin
as noted). Admin endpoints also accept the dashboard's session cookie together
with an `X-Relay-UI: 1` header.

| method & path | token | purpose |
|---------------|-------|---------|
| `GET /healthz` | — | liveness |
| `GET /ui` | — | web dashboard page |
| `POST /api/ui-link` | admin | mint a one-time dashboard sign-in link |
| `POST /api/session` | link token (body) | redeem a link for a session cookie |
| `POST /api/logout` | session cookie | end the dashboard session |
| `GET /install.sh`, `GET /agent.py` | — | worker bootstrap |
| `POST /api/register` | worker | enroll, returns `worker_id` |
| `GET /api/poll?worker_id=` | worker | long-poll for the next job |
| `POST /api/result` | worker | stream output / report completion |
| `POST /api/jobs` | admin | submit a job |
| `GET /api/jobs` | admin | list jobs |
| `GET /api/jobs/<id>` | admin | job status + accumulated output |
| `GET /api/workers` | admin | list workers |
| `GET /api/enroll` | admin | public base URL + worker token for the enroll command |

## Security notes

- Serve the coordinator over **HTTPS** so tokens aren't sent in the clear.
- The **admin token can run commands on every worker** — keep it secret; the
  worker token only lets a machine *join* and receive jobs.
- Run the agent as an **unprivileged user**; the sample systemd unit adds basic
  sandboxing you can tighten per workload.
- State is in memory: restarting the coordinator clears the job history and
  workers re-register on their next poll. Swap in a datastore if you need
  durable history.

## Platform notes

The agent runs on **Linux, macOS, and Windows**. On POSIX, sessions use a real
PTY (full terminal semantics). Windows has no `termios`/`pty`, so there sessions
fall back to a **pipe-backed** process — no prompt echo or TTY-only behavior,
but line-oriented tools like `adb shell` work fine. Set `RELAY_NO_PTY=1` to force
the pipe path on POSIX too. One-shot jobs, artifacts, and the server/client are
fully cross-platform.

## Limitations

- In-memory state (no persistence across coordinator restarts).
- At-most-once dispatch, no automatic retry of a job whose worker dies mid-run.
- Suited to a trusted pool of a handful to a few dozen workers, not a public
  multi-tenant service.

## License

MIT — see [LICENSE](LICENSE).
