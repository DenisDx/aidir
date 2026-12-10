# AI Director

**Resource-aware AI request orchestrator with universal endpoints.**

AI Director (aidir) sits between your clients and AI inference backends. It accepts requests in standard protocols (Ollama API, MCP), queues them with priorities, dispatches them to the appropriate workers, and returns responses — synchronously or via streaming. Multiple instances can run on the same server with full isolation.

```
Client → Endpoint → [Middleware chain] → Worker → upstream AI → Client
```

**License:** MIT. See [LICENSE](LICENSE).

## Features

- **Easy to install** : just clone it and run install.sh
- **Ollama-compatible endpoint** — drop-in replacement; point any Ollama client at aidir instead of Ollama directly
- **Priority task queue** backed by Redis
- **Pluggable workers** — loaded dynamically from `workers/<id>/app.py`
- **Opt-in lifecycle hooks** — simple Python experiments loaded from `hooks/`
- **Streaming support** — server-sent chunks forwarded to clients in real time
- **Usage metering** — per-model tokens, cost, speed, and limits, in the WebUI and in the API
- **WebUI** — dashboard with live task queue, resource view, and log streaming
- **Full isolation** — Python venv, Docker for Redis and nginx; no system-level dependencies modified

---

## Requirements

| Dependency | Notes |
|---|---|
| Python 3.11+ | with `python3-venv` |
| Docker + Docker Compose | for Redis and nginx |


```sh
sudo apt update && sudo apt install -y ca-certificates curl gnupg python3 python3-pip python3-venv && sudo install -m 0755 -d /etc/apt/keyrings && sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && sudo chmod a+r /etc/apt/keyrings/docker.asc && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null && sudo apt update && sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin && sudo systemctl enable --now docker && sudo usermod -aG docker $USER
```
---

## Installation

```bash
git clone --recurse-submodules https://github.com/DenisDx/aidir.git
cd aidir
./install.sh
```

`aiset`, the settings library, is a separate project tracked as a Git submodule.
`--recurse-submodules` fetches it with the rest; if you cloned without the flag,
initialise it once, or simply run `./install.sh`, which performs this step:

```bash
git submodule update --init --recursive
```

After updating aidir, use the same command to synchronize an existing checkout.
The installer refuses a different aiset commit rather than overriding local work.
If the host venv has a separately installed copy of aiset, point it at the
same checkout with `venv/bin/python -m pip install -e ./aiset`. Restart aidir
after updating the library so the running process uses the new code.

Optional config template selection:

```bash
# uses config.json5.example
./install.sh

# same as above
./install.sh config

# uses an explicit template filename
./install.sh config.json5.example
```

The script:
1. Checks prerequisites (Docker, Python, venv).
2. Creates or replaces `config.json5` from a selected config template when needed.
  If a template argument is passed explicitly, or if `config.json5` does not exist, the installer:
  - rotates backups: `config.json5.bak` -> `.bak.bak` -> `.bak.bak.bak`
  - keeps up to 3 backup generations
  - copies the selected template into `config.json5`
2. Creates .env file and fills required field in the dialogue mode 
3. Creates a Python virtual environment in `./venv/` and installs dependencies.
4. Builds Docker images, checks all aidir listener ports, then starts Docker containers (Redis, nginx).
  On a fresh installation, an occupied default port is replaced with the next available port and saved in `.env`.
  On an update, the installer proposes a replacement for an occupied configured port and asks for confirmation.
5. Adds a cron entry for periodic maintenance (`core/cron.py`).
6. Registers `core/app.py` as a `systemd` user service (`aidir.service`) and starts it.

On **re-install / update** the script rebuilds images and restarts services without touching existing data.

### WSL without system cron

When `crontab` is unavailable, set `cron.embedded` to `true` in `config.json5`.
AIDIR will run periodic maintenance, including log retention and model keep-alive
checks, inside its main process. The embedded scheduler runs only while AIDIR is
running and starts after the next service restart.

---

## Configuration

The shared cross-project settings library, aiset, lives in the
[aiset directory](aiset/) and is a **separate project with its own history**,
consumed as a Git submodule pinned to one commit. Its [specification](aiset/SPEC.md),
[amendments](aiset/SPEC_.md) and [service contract](aiset/SPEC_service.md)
belong to the library; the integration plan for this project is in
[plan_aiset_integration.md](plan_aiset_integration.md). See
[DOCUMENTS.md](DOCUMENTS.md) for the project document index.

### Updating the aiset library

aidir ships no copy of the library and does not vendor it. Work on aiset in its
own repository, then move the pointer aidir records:

```bash
cd aiset
git switch main            # a submodule checkout is on a detached HEAD
git pull --ff-only
# ...edit, test, commit and push aiset itself...
cd ..
git add aiset              # record the new commit in aidir
git commit -m "aiset: <what changed>"
```

`git status` in aidir shows `modified: aiset (new commits)` whenever the library
moved without the pointer being committed. That is the pin working, not noise.

A fresh clone or `git submodule update` leaves aiset **detached** at the pinned
commit. That is the correct read-only state for a consumer, and it is why `git
pull` there fails with `You are not currently on a branch`: a detached HEAD has
no branch to merge into. Run `git switch main` first, as above. If you commit
while detached, the commit belongs to no branch; switch to `main` before working,
or create a branch with `git switch -c <name>`.

Configuration is split into two files:

### `.env` — secrets and environment-specific values

Copy from `.env.example`. **Never commit this file** (it is in `.gitignore`).

| Variable | Default | Description |
|---|---|---|
| `AIDIR_INSTANCE` | `aidir1` | Key prefix in Redis; change if running multiple instances |
| `AIDIR_ROOT` | *(must set)* | Absolute path to the project directory |
| `REDIS_HOST` | `127.0.0.1` | Datastore host |
| `REDIS_PORT` | `6379` | Datastore port |
| `REDIS_PASSWORD` | *(empty)* | Datastore password (leave empty for no auth) |
| `REDIS_BACKEND` | `redis` | `redis` for plain Redis, `dragonfly` for SSD tiering; also selected by `install.sh` |
| `REDIS_MAXMEMORY` | `0` (Redis) / `3gb` (Dragonfly) | RAM cap such as `3gb`; `0` disables it |
| `REDIS_MAXMEMORY_POLICY` | `noeviction` | Eviction policy for plain Redis |
| `REDIS_MAXMEMORY_SAMPLES` | `5` | Keys sampled per eviction decision |
| `REDIS_LAZYFREE_LAZY_EXPIRE` | `false` | Free expired values asynchronously |
| `REDIS_LAZYFREE_LAZY_USER_DEL` | `false` | Free user-deleted values asynchronously |
| `OPENAIX_ENDPOINT_PORT` | `21434` | Port where aidir listens for OpenAIx/Ollama-compatible API clients |
| `OPENAIX_ENDPOINT_HOST` | `0.0.0.0` | Bind address for the OpenAIx endpoint |
| `MCP_ENDPOINT_PORT` | `20001` | Port where aidir listens for MCP JSON-RPC requests |
| `MCP_ENDPOINT_HOST` | `0.0.0.0` | Bind address for the MCP endpoint |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Upstream Ollama server URL |
| `WEBUI_PORT` | `20082` | WebUI backend listen port |
| `WEBUI_HOST` | `0.0.0.0` | WebUI backend bind address |
| `NGINX_HTTP_PORT` | `8080` | Public HTTP port exposed by nginx (must differ from `WEBUI_PORT`) |
| `ROOT_USER` | `admin` | WebUI login |
| `ROOT_PASSWORD` | `changeme` | WebUI password — **change this** |
| `LOG_WIPE_PERIOD` | `0` | Log cleanup interval in seconds (0 = disabled) |
| `CRON_PERIOD` | `1` | Cron run interval in minutes (any integer >= 1) |
| `REQUEST_TIMEOUT` | `100` | Max duration of one outbound HTTP call to an upstream LLM/API |
| `TASK_RESTART_WAIT_TIMEOUT_SECONDS` | `120` | Max graceful restart wait for active tasks before shutdown continues |
| `TASK_QUEUE_TIMEOUT_SECONDS` | `300` | Max time a task may wait before its first transition to `running` |
| `TASK_RUN_TIMEOUT_SECONDS` | `300` | Max total execution time after a task has started running |
| `TLS_CERT_PATH` | *(optional)* | Path to TLS certificate (handled by nginx) |
| `TLS_KEY_PATH` | *(optional)* | Path to TLS private key |

### Timeout semantics

The timeout model is split into three separate responsibilities:

- `REQUEST_TIMEOUT` limits one outbound HTTP request to an upstream LLM or API.
- `TASK_QUEUE_TIMEOUT_SECONDS` limits only the waiting period before the task starts running for the first time.
- `TASK_RUN_TIMEOUT_SECONDS` limits the task after it has started running, including tool loops and multiple LLM calls.

Important rule:

- if a task reaches `running` just before queue timeout expires, queue timeout no longer applies to that task
- from that point on, only `TASK_RUN_TIMEOUT_SECONDS` can stop it

`TASK_RESTART_WAIT_TIMEOUT_SECONDS` is separate from task lifecycle timing. It is used only during graceful restart/shutdown to decide how long the service should wait for already running tasks before forced cancellation.

### `config.json5` — active system configuration

This is the live runtime config used by the installed instance.
It is not tracked in git and may be replaced by `install.sh` from a template when:

- you pass an explicit config template argument to `install.sh`
- `config.json5` is missing

The tracked template shipped with the repository is `config.json5.example`.
You can add more templates in the repository root and select one by passing its filename to `install.sh`.

JSON5 format (comments and trailing commas allowed). Uses `${VAR}` and `${VAR:-default}` substitution from `.env`. Contains no secrets or machine-specific paths directly.

**A reload re-applies what may change at runtime.** `systemctl --user reload aidir`
(SIGHUP) or the **Reload settings** button in the WebUI re-read the file and
re-initializes the workers, so a new provider, a new timeout or a new tool set
takes effect at once. The resource registry is updated in place, so the memory a
running task holds is not thrown away. The structural sections — the listeners
and the WebUI — are **reported** instead: they need a restart, and the log says
which ones changed.

Key sections:

- **`endpoints`** — which APIs to expose and on which ports
- **`workers.items`** — per-worker config (logging overrides, upstream provider, per-call `request_timeout`)
- **`models.providers`** — upstream AI providers (Ollama local/remote, OpenAI-compatible)
- **`webui`** — WebUI port, auth mode, users
- **`tasks`** — restart drain timeout plus queue/run lifecycle timeouts
- **`logging`** — log levels per subsystem (0=EMERG … 7=DEBUG)
- **`billing`** — the usage metering database, the periods, and the instance limits
- **`resources`** — hardware resources to track (VRAM etc.; enforced in future releases)

### Usage metering, cost, and limits

aidir counts every LLM call: the tokens, the timing, the failures, the cost, and
the speed per model and per context size. The counters live in a local SQLite
database (`logs/usage.sqlite` by default), never in the task store, and no
prompt, response, or file content is written into it.

The **`LLM statistic`** tab of the WebUI shows the totals, the per-model table,
the speed by context size, and the state of the limit rules. The period bar
opens on the last 24 hours and can switch to external or internal calls only.
The same counters are available as `/api/usage/*` routes, in `/stats`, in
`/metrics`, and in the `aidir.usage` block of `/v1/models`.

The cost is an estimate unless the provider reports one. OpenCode Go reports
`usage.cost` and `usage.opencode.allowance`; the reported amount is used and
kept apart from the computed one.

The configuration:

```json5
{
  "billing": {
    "enabled": true,
    "database": "logs/usage.sqlite",
    "timezone": "UTC",          // the timezone of the calendar windows
    "currency": "USD",
    "retention": { "hourly_days": 2, "daily_months": 24 },
    "limits": []                // limits of the whole instance
  },
  "models": {
    "providers": {
      "opencode_go": {
        "models": [
          {
            "id": "glm-5.3",
            "billing": {
              "prices": {                       // per million tokens
                "prefill_per_million": 1.40,
                "cached_prefill_per_million": 0.26,
                "generation_per_million": 4.40
              },
              "limits": [
                {
                  "id": "model_5h",
                  "period": "5h",               // 1h, 5h, 1d, 1w, 1M
                  "mode": "rolling",            // or calendar
                  "max_generation_tokens": 150000,
                  "max_money": 12,
                  "action": "warn"              // warn, route, or block
                }
              ]
            }
          }
        ]
      }
    }
  }
}
```

A smart alias accepts the same `billing` block. Without prices of its own, the
alias shows the summed cost of the concrete models it called.

`action: "block"` stops the model when the limit is reached and answers the
next request with `429` and `BUDGET_EXCEEDED`; `action: "route"` removes the
candidate from the smart routing. The block is sticky: the model stays stopped
until the counters are reset, either from the tab or with
`POST /api/usage/limits/reset`.

#### Settings schema and the generated editor

Every configuration file has a **descriptor**: a schema that names every key,
its type, its constraints, whether it holds a secret, how the running system
picks a change up, and the text a user reads while editing it.

| File | Describes |
|---|---|
| `config.descriptor.json5` | `config.json5` |
| `config.types.json5` | reusable shapes shared by all descriptors |
| `workers/<type>/<id>/descriptor.json5` | that worker's `config.json5` |

A worker may keep its own `config.json5` next to `app.py`. Its keys are merged
under `workers.items.<id>`, and the root entry wins on every key present in
both.

The configuration subsystem is built on the [aiset](aiset/) library, and it is
the only implementation:

- every read is schema-validated, and every write is one atomic,
  revision-checked operation committed under a lock;
- an undeclared key is a hard error, so a configuration file that no longer
  matches its descriptor stops startup with a precise diagnostic instead of being
  silently accepted;
- comments, quoting and `${VAR}` placeholders survive every write; everything
  else in the file is preserved byte for byte;
- credentials keep their placeholder in the file. In both the source and
  effective views, users without secret-read permission can inspect public
  fields alongside a secret, but not the secret or the enclosing object's
  combined value;
- `config.json5.lock`, `config.json5.back…` and `config.json5.conflicted.*.back`
  appear next to the file (write lock, backup chain, preserved rejected copies),
  and a rejected external edit is restored instead of being served;
- the **Settings** tab of the WebUI is a generated editor built from the
  descriptor, with a document selector for the root configuration and for every
  worker-local configuration;
- next to the editor, a **configuration assistant** answers questions about the
  configuration in plain language and proposes changes. It reads authorised nodes
  and returns validated operations, which arrive in the tree as a staged batch:
  the assistant never writes the file, and a change reaches disk only when you
  press **Save**. It uses this project's own OpenAI-compatible endpoint, so it
  needs no second provider and no second set of credentials;
- the `ai` section of `config.json5` configures the assistant. `ai.model`
  defaults to `local-only`, a model that answers from this machine or from
  192.168.1.110 and never leaves the network. The assistant's own principal
  holds read and validate permissions only: it can inspect public settings,
  but it cannot read secrets or commit changes;
- the editor's JS and CSS are served by the library, not copied into
  `webui/frontend/`. The page requests them from `/api/settings/assets/`, so they
  travel the same route nginx already forwards to the WebUI backend;
- the design of the editor belongs to this project, in
  `webui/frontend/settings.css`: the library ships markup and light-theme
  defaults, and a generated interface cannot guess the design of the host. The
  stylesheet loads after `aiset.css` and must stay there, since equal specificity
  is decided by order. `test_settings_styles.py` fails if a class the editor emits
  is left undesigned, if the order is reversed, or if a library rule outranks the
  theme;
- the previous raw whole-file editor and the seven-field logging form are gone.
  Each node can still be edited as raw source, and a change is staged until
  **Save** commits the whole batch.

The old `/api/config` whole-file export is gone. The editor uses tree snapshots
instead.

Validate the descriptors and the shipped files at any time:

```bash
# descriptor grammar (must print valid: True and exit 0)
PYTHONPATH=aiset/src venv/bin/python -m aiset.cli validate-descriptor \
    config.descriptor.json5 --strict --typedef config.types.json5 --format text

# the active configuration, shipped template and worker defaults
venv/bin/python -m unittest -v test_config_descriptor.py

# the host adapter
venv/bin/python -m unittest -v test_settings_backend.py
```

The migration plan and the reasoning behind the change are in
[plan_aiset_integration.md](plan_aiset_integration.md).

### Hooks

Hooks are administrator-controlled Python files for quickly trying lifecycle
behavior without changing core code. They are discovered from `hooks/<id>.py`
or `hooks/<id>/app.py` and are disabled unless the module sets `ENABLED = True`.

The bundled `hooks/example.py` is a disabled no-op template. The optional
`hooks/llama_cpp_empty_response_recovery.py` restarts an aidir-owned local
llama.cpp provider and retries one empty OpenAI-compatible response. See
[proposal_hooks.md](proposal_hooks.md) for the event API and safety rules.

### Resource sensor monitoring

Each resource may optionally define `monitoring`. aidir runs each configured
sensor command at `poll_interval` seconds, parses one numeric value, and shows
the latest value and alert/error state on the Resources panel. Availability
and model-startup failures get a prominent `RESOURCE ERROR` banner. Failures
limited to sensors or threshold alerts get `RESOURCE DEGRADED`, because the
resource can still be schedulable. Both states highlight the row. Commands run
as the aidir service user; only trusted administrators must be able to edit the configuration.

```json5
{
  id: "local_machine",
  type: "cuda",
  devices: [0],
  limits: { VRAM: 10000 },
  monitoring: {
    poll_interval: 10,
    command_timeout: 5,
    sensors: [
      {
        id: "gpu_temperature",
        label: "GPU temperature",
        unit: "C",
        command: "nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits",
        threshold: {
          operator: "above",
          value: 85,
          reactions: ["notify", "release_resource"],
          cooldown: 300
        }
      },
      {
        id: "cpu_temperature",
        label: "CPU temperature",
        unit: "C",
        command: "sensors",
        pattern: "Package id 0:\\s+\\+([0-9.]+)",
        threshold: { operator: "above", value: 90, reactions: ["notify"] }
      }
    ]
  }
}
```

Without `pattern`, a command writes one finite number, or one reading per
configured device on separate lines as `value` or `index,value`. With
`pattern`, its first capture group is parsed as the number; use `match_group`
to select another numbered or named group. This accommodates motherboard and
fan readings from `sensors`, SSD readings from a configured `smartctl` command,
and any other executable probe.

A threshold uses `above` (strictly greater than) or `below` (strictly less
than). `notify` records a visible alert and a warning in the system log.
`release_resource` reuses the dashboard's safe release behavior: it unloads
only idle models, and reports that active tasks prevent release rather than
interrupting them. Reactions run once on crossing a threshold, then no more
often than `cooldown` seconds (300 seconds by default); a normal reading re-arms
the sensor.

### Multiple GPUs

A resource may declare the hardware devices it owns:

```json5
{
  id: "local_gpu1",
  type: "cuda",
  devices: [1],
  limits: { VRAM: 2000 },
  units: { VRAM: "MiB" }
}
```

Sensor and availability commands may report every GPU and return one reading
per line. Each line is either a plain value or `index,value`. When `devices` is
set, indexed readings for other devices are ignored and every listed device
must be present. A single unindexed value remains unscoped, so CPU and SSD
sensors on a GPU resource are not labelled as GPU readings.

For a resource that contains several devices, `availability.aggregate` chooses
how free capacity is combined: `min` (the default and fail-closed choice),
`max`, or `sum`. Use `sum` only when the provider really splits a model across
all listed devices. Sensor thresholds are evaluated per device, and snapshots
keep the per-device values. Cards with different capacity or purpose should
normally be configured as separate resources.

### Resource availability commands

A resource can define `availability.command` to make scheduling use measured
free capacity rather than only aidir's task reservations. The command runs at
the resource monitoring interval and immediately before a task that requires
the resource is dispatched.

```json5
{
  id: "local_machine",
  type: "cuda",
  devices: [0],
  limits: { VRAM: 22000 },
  units: { VRAM: "MiB" },
  availability: {
    command: "nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits",
    metric: "VRAM",
    unit: "MiB",
    command_timeout: 5
  },
  monitoring: { poll_interval: 10 }
}
```

The command must write one finite numeric free-capacity value to standard
output, or one `index,value` line per configured device. `metric` must exist in
`limits`. When both `availability.unit` and
`units.<metric>` are set, they must match; an omitted unit is treated as an
empty string and leaves unit consistency to the administrator. A failed
pre-dispatch availability command fails closed for that resource, but periodic
monitoring continues and restores it automatically after a successful command.
Commands are executed by the aidir service user and must be configured only by
trusted administrators.

### Peer resource availability

For a resource without `availability.command`, aidir treats an `api: "openaix"`
provider as a potential aidir peer. It probes the peer resource before
dispatching a task and periodically every 10 seconds when no
`monitoring.poll_interval` is configured. The peer is identified by its
OpenAIx resource endpoint and incompatibility is cached only until restart;
timeouts and transport failures are retried.

```json5
{
  id: "remote_gpu",
  type: "cuda",
  limits: { VRAM: 22000 },
  units: { VRAM: "MiB" },
  provider: "remote_aidir",
  availability: {
    peer_resource_id: "gpu_0",
    request_timeout_ms: 1500
  }
}
```

On the peer's OpenAIx endpoint, `peer_resources.auth_mode` controls access to
`/v1/resources` and `/api/resources`. An explicit value wins; otherwise the root
`default_auth_mode` applies. The root default is `endpoint`; the shipped
configuration sets `disabled` so existing deployments keep working. `disabled`
permits read-only resource discovery on a trusted network; `endpoint` requires
the normal bearer-token and environment authorization checks. With `endpoint`
the reading side needs the credentials: give the provider an `auth` block with
the token the peer knows (see "Peer task visibility" below).

### Peer task visibility

The dashboard merges active tasks from every `api: "openaix"` provider into the
local task queue. Rows from another instance show their source instance, worker,
and resolved model; their actions are read-only. The peer endpoint serves
`GET /v1/tasks`, returning only active task summaries without request or
response bodies. `peer_tasks.auth_mode` on the peer's `openaix` endpoint controls
that route: an explicit value wins; otherwise the root `default_auth_mode`
applies. The root default is `endpoint`, while the shipped configuration sets
`disabled` so an existing deployment needs no extra configuration. `endpoint`
requires the normal bearer-token and environment authorization checks. Both the
local and remote instances must run a version that provides this route.

When `endpoint` is selected, **the reading side must carry a token**: give the
provider an `auth` block with the token the peer knows in its `users.items`:

```json5
"remote_aidir_110": {
  "api": "openaix",
  "baseUrl": "http://192.168.1.110:21434",
  "auth": { "type": "bearer", "token": "${PEER_AIDIR_TOKEN}" },
  "models": [ ... ]
}
```

Without it, the peer answers `401` and this instance sees neither its task list
nor its resource availability. `./doctor.sh --only auth` reports every provider
that is missing the credentials.

The dashboard's Model column shows the concrete model selected for a smart
route. A secondary line shows the requested alias and the provider.

### Safe resource telemetry

Use `telemetry.sensors` to explicitly allow selected existing sensor readings in
the local WebUI and peer resource responses. This whitelist exposes only a
reading's ID, label, unit, value, status, timestamp, and error; it never
exposes the sensor command or monitoring configuration.

```json5
{
  telemetry: {
    sensors: ["gpu_temperature"]
  }
}
```

### Audit storage and task retention

`logging.audit` stores task-correlated client and LLM request/response events in
`logs/audit/`. JSON and small UTF-8 text bodies are inline; binary bodies and
bodies larger than `logging.audit.max_inline_body_bytes` are file-backed. The
default inline limit is 1 MiB. Audit partitions are retained according to
`retention_days` and `max_total_bytes`; `emergency_max_total_bytes` is used only
when normal retention cannot keep storage within the emergency limit, and it
never removes the current day's partition.

The authenticated Task Viewer exposes compact task summaries at
`/api/tasks/viewer/search`. Individual task details include an audit-event
manifest at `/api/tasks/viewer/{task_id}/detail`; request and raw event bodies
are loaded only through `/api/tasks/viewer/{task_id}/request` and
`/api/tasks/viewer/{task_id}/raw`. File-backed bodies use the opaque
`/api/tasks/viewer/audit-files/{file_id}` endpoint. When the client-request
audit event is no longer available, Show Request falls back to the task payload
stored in Redis.

External terminal task metadata is removed by cron after
`tasks.external_task_live` seconds (default: 86400). Queued and running tasks
are never removed by this retention job. On service startup, persisted queued
agent and tool tasks are restored before scheduling; malformed queue members
are quarantined, while persisted running tasks are marked failed with
`SERVICE_RESTARTED` rather than replayed.

### Datastore: Redis or Dragonfly

Plain Redis remains the default. Redis and Dragonfly use the same task layout
and can read older inline hashes without migration.

Finished tasks are written in a split layout: the task hash keeps small
metadata, while `payload`, `result`, `upstream_response` and
`llm_call_history` move to one compressed string key
(`<instance>:taskbody:<id>`). Cron converts terminal tasks written by older
versions in batches (`tasks.body_offload_batch`). The compression level is
`tasks.body_compression_level` (0 disables compression without discarding the
body). Do not set `tasks.body_storage: false` to select the old layout: the
current writer and cron conversion intentionally discard the body in that
mode. The offload work budget includes skipped tasks, preserves unfinished
SCAN pages, and changes a task only when it still matches the inline terminal
snapshot that was read.

This layout lets Dragonfly move cold bodies to an SSD while keys and metadata
stay in RAM. `install.sh` asks which backend to use and keeps the choice in
`.env` (`REDIS_BACKEND`); the base `docker-compose.yml` always starts Redis, and
the installer adds `docker-compose.dragonfly.yml` when Dragonfly is selected.
Dragonfly requires a memory lock limit and `seccomp=unconfined` because SSD
tiering uses io_uring. The RAM budget is `redis.maxmemory` (`REDIS_MAXMEMORY`),
for example `3gb`; it is not a capacity limit because bodies can live on disk.

To convert an existing Redis installation, back it up, stop writers (including
cron), keep the source datastore running, and use an empty destination database
on a second port:

```bash
python -m core.migrate_datastore \
  --source-port 6379 --dest-port 6380
```

The tool copies strings, hashes, sets, sorted sets and lists, and writes
terminal task bodies in the split layout. Every key is replaced atomically
rather than merged, duplicate SCAN entries are ignored, and task body keys
inherit the metadata TTL. A damaged split task fails without replacing a good
destination task. Reruns therefore repair a partial destination; a key-copy
error still makes the command exit nonzero. Check counts, sampled bodies and
expirations before switching traffic.

### llama.cpp providers

Set a provider's `api` to `llama-cpp` to use `llama-server` through its OpenAI-compatible API. `call_llama_cpp` automatically converts incoming Ollama requests to `/v1/chat/completions`; OpenAI requests follow the same internal route.

llama.cpp HTTP errors are returned with the original status, complete response body, and content type, without replacing their message, code, type, or extra diagnostic fields with an aidir error envelope. This also applies to streaming requests rejected before their first output. Once streaming has begun, the original JSON error is forwarded as an SSE or NDJSON error event; the already-sent HTTP status cannot change. Connection failures and timeouts still use aidir's own error handling.

Use `exec_cmd` for a local server command. aidir starts it on demand, waits for
`/health`, and records its PID in `logs/llama_cpp_servers.json`. Only such recorded
processes are stopped when shared resources need VRAM. An already healthy server is
treated as external and is never stopped. Leave `exec_cmd` empty for an externally
managed or remote server.

The managed server inherits the environment of the aidir process, which includes
the values of `.env`. A service that starts under systemd has a much smaller
environment than an interactive shell, so a variable the upstream needs — for
example `CUDA_VISIBLE_DEVICES` or `LD_LIBRARY_PATH` — should be declared
explicitly:

```json5
{
  "exec_cmd": "~/llama-cpp-src/llama-cpp-turboquant/build/bin/llama-server -m model.gguf --port 8888",
  "env": { "CUDA_VISIBLE_DEVICES": "0", "LD_LIBRARY_PATH": "/usr/local/cuda/lib64" }
}
```

The server's output is copied into `logs/local_llama_cpp.log` (or
`logs/llama_cpp_<id>.log`) and into the aidir log with the tag `llama_cpp`. If the
server does not become ready, the exit status and its last output lines are
reported before the process is stopped, so the cause is not lost with it.


For a `llama-cpp` provider, resource `keep_alive` means restart-on-failure during its active window; it does not send API pings. Smart routes probe a running provider via `/v1/models`; an unavailable provider with `exec_cmd` remains eligible for lazy startup after the scheduler has freed resources. A healthy managed server is adopted across an aidir restart; only an unhealthy inherited process is stopped.

For Ollama resources, `keep_alive` is counted from the last real model use. Periodic keep-alive pings do not move that timestamp, so a model is not kept in VRAM indefinitely. On startup aidir restores idle-model reservations from the Redis activity records, so the dashboard and the scheduler still see models that survived a crash; an explicit force-unload also removes the matching activity record.

### Prefix-affinity smart routing and parallel sessions

Smart `first_available` models keep requests with the same context head on the
same concrete executor. A smart `direct` model has exactly one candidate and
routes to it under the same admission rules. Affinity depends only on the request
context, not on the alias or client. The default behaviour is enabled in
`routing`:

```json5
routing: {
  remote_refusal_grace_seconds: 60,       // retry a busy remote before failing
  kv_affinity: {
    enabled: true,
    resource_wait_timeout_seconds: 60,     // wait for a warm model
    cold_model_wait_timeout_seconds: 0,    // never wait for an unloaded model
    max_queue_diff_len: 8,                 // absolute queue head start
    max_queue_diff_part: 3.0,              // and relative multiplier
    resource_history_window_seconds: 600,
    resource_blocked_ratio: 0.5,
  },
}
```

### Duplicate model ids and sticky routing

Several providers may expose the same external model id, for example different
Strata configurations that share one port and one physical model. aidir writes a
startup warning that names every ambiguous id and its providers.

When a request matches more than one provider/model, routing prefers a candidate
that is already loaded or executing. This keeps tasks on the model that was
loaded first instead of stopping it to start an equivalent one, which previously
caused a load/unload loop on a shared port. The behaviour is intentional: an
ambiguous id **sticks** to the loaded candidate. Give each provider a unique
alias (and use that alias from clients) when the choice must not be ambiguous.

Affinity follows the selected executor. It is dropped when the executor fails
or is known to have unloaded the model. It is also dropped when its queue is
longer than the least loaded alternative by both configured thresholds, or when
a warm model has been blocked by resource memory for longer than the wait
timeout. A cold model is not worth waiting for because its cache is already gone. The router never stores prompt text: it keeps a truncated HMAC of a
context prefix and a byte length.

Before a task is handed to a remote instance, aidir asks that instance whether
the model can run. A refusal excludes that candidate for the route resolution, so
a local candidate that is warm can serve the request instead. When no candidate
is left, a `capacity` refusal (for example a temporarily busy model reporting
`admission=concurrency`) is retried for `routing.remote_refusal_grace_seconds`
before the task fails. Set it to `0` to restore immediate failure. After the
grace window the task fails with `REMOTE_CANNOT_RUN` and a message naming the
provider, the model and the reason.

A remote that does **not** answer is a different case: it may be restarting. The
candidate is skipped for that attempt only, the task is re-routed to any
candidate that can take it, and if there is none the task keeps waiting for the
remote — bounded by `tasks.queue_timeout` — so it goes back to the remote as soon
as it answers.

No task waits without a bound. A request may not remove the timeout of its own
task: `timeout: 0` and `queue_timeout: 0` fall back to the configured defaults.
A task that leaves the queue before it runs — a client disconnect, for instance —
is marked canceled, and the cron cycle fails the tasks whose hash says `queued`
while no queue holds them, so the dashboard never shows a task that waits forever.

The **System health** card of the dashboard shows why the execution is not moving:
how many tasks wait and why, one line per reason, plus the tasks that were left
in no queue and the providers that failed to start. The same reasons appear in
the `Waiting for` column of the task tables, so a task that waits for a remote
instance says so, and names the instance. The log is not the only channel: the
default log level hides the deferral messages, so the status is the one that is
always visible.

`./doctor.sh --only namespaces` reports the instance namespaces that hold task
data next to the configured one, with the command that removes the ones you no
longer need. The WebUI sessions belong to one instance, so a session created on
another instance does not open this one.

A model may serve several concurrent requests when its runtime has enough
slots. Set `maxConcurrentRequests` and the incremental cost of one request in
`sessionResources`; `resources` remains the one-time model footprint:

```json5
{
  "id": "qwen3.8-27b-local",
  "resources": {"local_machine": {"VRAM": 19000}},
  "maxConcurrentRequests": 4,
  "sessionResources": {"local_machine": {"VRAM": 1200}}
}
```

The scheduler reserves the base footprint once and one session per active
request. `maxConcurrentRequests` is enforced even for a model that declares
no `resources` or `sessionResources`. The admitted count is the smaller of `maxConcurrentRequests` and the
sessions that fit in free memory. For Ollama, keep `maxConcurrentRequests` in
line with `OLLAMA_NUM_PARALLEL`; for llama.cpp, do not exceed `--parallel`. The
default remains `1`, which is the previous single-request behaviour. Queue-state
responses expose `admission`, `model_loaded`, `active_count`,
`max_concurrent_requests`, `session_resources`, and `memory_slots` when known.

Model details and queue-state responses also expose `concurrency`: reserved and
active counts, the configured model ID, and the owning task/worker IDs. Aliases
share the same admission and loaded-model identity as their configured ID.
Reservations remain owned until cleanup finishes, including cancellation before
worker entry and repeated cancellation during cleanup; increasing timeouts is
not needed to release them.

`/health.runtime.scheduler` reports live runners, cleanup errors, and model
admissions. `orphaned_consumers` identifies owners without a tracked runner;
`unowned_active_count` and `unowned_reserved_count` identify counts without an
owner record. These are diagnostic signals, not instructions to reset counters
while requests may still be running. `/health.tasks[].waiting` reports each
task's current deferral reason and, for single-model concurrency waits, the slot
owners. The WebUI system-health API includes the same scheduler snapshot.

`sessionResources` is the measured headroom the next session needs, not the
model's base footprint. A loaded model can still report `admission:
"session_memory"` when the free VRAM left beside it is smaller than that value;
the task then waits until memory is released. For a llama.cpp server that
preallocates both `--parallel` slots at startup, set this value to the small
incremental amount, not to the whole KV cache. Otherwise the second request can
never be admitted even though the model is loaded and the server has a free slot.

### Internal tool injection

By default aidir does **not** inject its internal tools when the request has no
`tools` field. The root key restores the previous behaviour:

```json5
default_tool_injection: true
```

The policy is resolved in this order:

1. `workers.items.<worker_id>.default_tool_injection: false` — hard off for that
   worker.
2. The model's own `default_tool_injection` (`true` or `false`), for both smart
   models and concrete providers such as `llama-cpp`.
3. `workers.items.<worker_id>.default_tool_injection: true` — default for that
   worker when the model does not decide.
4. Root `default_tool_injection`; absent or `false` means no automatic
   injection.

A request that carries `tools: []` or `tools: null` disables injection for that
call. A request with a non-empty `tools` list is caller-owned and is never
replaced by the defaults.

### Anthropic Messages providers and endpoint

Set an endpoint's `api` to `anthropic` to expose `POST /v1/messages`,
`POST /v1/messages/count_tokens`, and `GET /v1/models` for Anthropic SDK clients
and coding agents. Client credentials use `x-api-key` or `Authorization: Bearer`
and are checked against the same `users.items` tokens as the other endpoints.

Set a provider's `api` to `anthropic` to reach Anthropic-compatible servers
through `POST {baseUrl}/v1/messages`. Use `auth.type: "x-api-key"` for
Anthropic-native authentication or `auth.type: "bearer"` for gateways that use
Bearer credentials. `anthropic_version` defaults to `2023-06-01`; the
model-level `max_output_tokens` field supplies `max_tokens` when an OpenAI or
Ollama client omits it.

A mixed provider can override the transport per model:

```json5
{
  "endpoints": [
    {"id": "anthropic", "api": "anthropic", "port": 21435, "worker": "openaix"}
  ],
  "models": {
    "providers": {
      "anthropic_cloud": {
        "api": "anthropic",
        "baseUrl": "https://api.anthropic.com",
        "auth": {"type": "x-api-key", "key": "${ANTHROPIC_API_KEY}"},
        "models": [{"id": "claude-sonnet-4-6", "alias": "claude", "max_output_tokens": 8192}]
      },
      "opencode_go": {
        "api": "opencode-go",
        "baseUrl": "${OPENCODE_GO_BASE_URL:-https://opencode.ai/zen/go}",
        "auth": {"type": "bearer", "token": "${OPENCODE_GO_API_KEY}"},
        "models": [
          {"id": "glm-5.3", "alias": "opencode-glm-5.3"},
          {"id": "minimax-m3", "alias": "opencode-minimax-m3", "protocol": "anthropic-messages"}
        ]
      }
    }
  }
}
```

`protocol` accepts `chat-completions` and `anthropic-messages`; without it, the
provider `api` decides the default. OpenCode Go Qwen, MiniMax, and Claude models
use `anthropic-messages`, while GLM, Kimi, DeepSeek, and MiMo keep Chat
Completions. Sessions, `User-Agent`, and credentials remain owned by the
OpenCode Go worker on both paths.

Native Anthropic responses and SSE streams are returned byte for byte when the
upstream also speaks Messages. Cross-protocol requests are converted, including
system prompts, images, tool use and tool results, usage, stop reasons, and
errors. Thinking blocks keep their signatures only while the corresponding
assistant turn is unchanged; the stream preserves the signature, and a context
rewrite drops it with a warning.

`count_tokens` is a deterministic local estimate and does not create a task or
call a model.

### Network ports and routing map

Runtime topology:

```text
browser/client
  -> host:8080 (nginx in docker, public HTTP + WS)
  -> host:21434 (OpenAIx/Ollama-compatible endpoint)
  -> host:21435 (Anthropic Messages endpoint)
  -> host:20001 (MCP endpoint)

nginx:80 in container
  -> host:${WEBUI_PORT} (WebUI backend, default 20082)

core app
  -> host:${REDIS_HOST}:${REDIS_PORT} (Redis, default 127.0.0.1:6379)
  -> ${OLLAMA_BASE_URL} (upstream Ollama, usually 127.0.0.1:11434)
```

#### Ports

| Port | Service | Traffic | Source of truth | Change path |
|---|---|---|---|---|
| `8080` | nginx public entrypoint | HTTP + WebSocket | `.env: NGINX_HTTP_PORT`, `docker-compose.yml` | Change `.env`, then `docker compose up -d nginx` |
| `20082` | WebUI backend | HTTP + WS upstream for nginx | `.env: WEBUI_PORT`, `config.json5` | Change `.env`, then restart aidir |
| `21434` | OpenAIx endpoint | HTTP | `.env: OPENAIX_ENDPOINT_PORT`, `config.json5` | Change `.env`, then restart aidir |
| `20001` | MCP endpoint | HTTP JSON-RPC | `.env: MCP_ENDPOINT_PORT`, `config.json5` | Change `.env`, then restart aidir |
| `6379` | Redis | TCP | `.env: REDIS_HOST`, `.env: REDIS_PORT`, `docker-compose.yml` | Change `.env`, then `docker compose up -d redis` |
| `11434` | Ollama upstream | HTTP | `.env: OLLAMA_BASE_URL` | Change `.env`, then restart aidir if needed |

Rules:

- nginx always listens on container port `80`; Docker publishes it to host `${NGINX_HTTP_PORT}`.
- HTML and WebSocket share the same public nginx port. WS uses `/ws/*`; it does not need a separate port.
- nginx forwards three prefixes to the WebUI backend and serves everything else from `webui/frontend`:
  `/api/`, `/ws/` and `/assets/`. A path that names a file extension and is not found returns `404`
  rather than the SPA page, so a missing script cannot arrive as `text/html` with status `200`.
- The settings editor assets come from the installed `aiset` package, not from this repository. The page
  therefore requests them under the API prefix (`/api/settings/assets/aiset.js`), which nginx already
  forwards; requesting them at `/assets/` works as well, but depends on the proxy rule above.
- Before Docker or the core app starts, `install.sh` checks the Redis, nginx, WebUI, OpenAIx, and MCP listener ports.
  It reserves each selected port during that check, so the aidir services cannot be assigned the same host port.
- For a new `.env`, an occupied port is automatically changed to the next free TCP port. For an existing `.env`,
  the installer shows the suggested replacement and waits for confirmation; non-interactive runs fail rather than
  changing a configured port without consent.
- On a re-install, aidir stops only the current instance's core service and Compose containers before checking ports,
  so their existing listeners do not appear as external conflicts.
- The nginx container reaches the WebUI backend through Docker's
  `host.docker.internal` host-gateway and renders the upstream port from
  `WEBUI_PORT` at startup. It then runs `nginx -t` on the rendered
  configuration before serving traffic. Change `WEBUI_PORT` in `.env` and
  recreate the nginx container.

#### Routes

Public nginx entrypoint: `http://HOST:${NGINX_HTTP_PORT}`

| Route | Type | Destination |
|---|---|---|
| `/` | HTTP | Static frontend from `webui/frontend` |
| `/api/*` | HTTP proxy | `http://host.docker.internal:${WEBUI_PORT}` |
| `/ws/*` | WebSocket proxy | `ws://host.docker.internal:${WEBUI_PORT}` |

WebUI backend: `http://HOST:${WEBUI_PORT}`

| Route group | Type | Purpose |
|---|---|---|
| `/api/auth/login`, `/api/auth/me`, `/api/auth/logout` | HTTP | Session management |
| `/api/tasks`, `/api/status`, `/api/logs` | HTTP | Runtime state and logs |
| `/api/workers/models`, `/api/endpoints/info` | HTTP | Catalog and metadata |
| `/api/test/llm`, `/api/test/mcp`, `/api/test/agent/*`, `/api/test/agent` | HTTP | UI-side test/proxy routes |
| `/api/restart` | HTTP | Graceful restart request |
| `/ws/logs` | WebSocket | Live log stream |

OpenAIx endpoint: `http://HOST:${OPENAIX_ENDPOINT_PORT}`

Use `/v1/models/{model}` to inspect one model's state and the queue-state routes to see whether a provider/model can start immediately and how many queued tasks already target it. Model ids may contain slashes; pass them literally or percent-encoded (`org%2Fmodel`).

| Route | Type | Purpose |
|---|---|---|
| `/api/chat` | POST | Ollama-compatible chat |
| `/api/embed` | POST | Ollama-compatible non-streaming embeddings |
| `/api/tags` | GET | Ollama-style models list |
| `/api/show` | POST | Configured Ollama-style model metadata (`name` required) |
| `/v1/chat/completions` | POST | OpenAI-compatible chat |
| `/v1/embeddings` | POST | OpenAI-compatible non-streaming embeddings |
| `/v1/models` | GET | OpenAI-style models list with `aidir` state |
| `/v1/models/{model}` | GET | One model with resources, queue and readiness state |
| `/api/providers/{provider}/models/{model}/queue-state` | GET | Read-only queue state for a provider/model pair |
| `/v1/providers/{provider}/models/{model}/queue-state` | GET | Read-only queue state for a provider/model pair |
| `/health` | GET | Resources, loaded models, telemetry and provider statuses |
| `/stats` | GET | JSON service statistics |
| `/metrics` | GET | Prometheus text metrics |

##### Client label in `/health`

Every task in `/health.tasks` carries a `client` label. Set it explicitly with
the `X-Aidir-Client` header or a `client` field in the request body:

```bash
curl -s http://127.0.0.1:21434/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Aidir-Client: digest-worker' \
  -d '{"model":"qwen3.5:0.8b","messages":[{"role":"user","content":"hi"}]}'
```

```bash
curl -s http://127.0.0.1:21434/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.5:0.8b","client":"digest-worker","messages":[{"role":"user","content":"hi"}]}'
```

Precedence: `X-Aidir-Client` header, then the body `client` field, then the
matched API user login, otherwise `anonymous`. The body field is removed before
the request is sent upstream. Labels are trimmed to 64 printable characters.
`/health.tasks[].client_source` reports `header`, `body`, `api_user`,
`anonymous`, or `internal`.

#### Chat response transparency

For direct chat calls with matching client and executor protocols (OpenAI/OpenAI or Ollama/Ollama), aidir returns the executor's original response body and content type. Streaming preserves the original SSE or NDJSON events, including reasoning, unknown fields, IDs, timestamps, multiple choices, usage details, and stream terminators. Reasoning is not substituted for an empty answer.

For OpenAI, Ollama, and Anthropic streams, the final success event is delivered
only after the task reaches its terminal state. This prevents a client closing
after a complete response from canceling the still-finalizing task; disconnects
before the final event continue to cancel active work. A disconnect while waiting
for the first response also cancels queued or running chat and embedding tasks.

Two exceptions apply:

- **Internal multistep tool execution:** intermediate model/tool turns remain inside aidir. Only the final answer is returned, with reasoning fields removed after an internal tool actually executes. Usage statistics and other final-response fields remain available. Streaming may be synthesized from the final synchronous tool-loop response.
- **Different protocols:** aidir converts the response envelope as closely as possible, preserving reasoning and compatible additional fields. Ollama `thinking` is exposed as OpenAI `reasoning_content`, and OpenAI reasoning is retained as Ollama `thinking` alongside its original fields. Native-only fields can remain as extensions; byte-for-byte identity is not possible across protocols.

Caller-owned tool definitions do not trigger aidir's internal tool loop and retain native streaming.

Completed, error-free OpenAI SSE chat responses are displayed in audit logs as one reconstructed final JSON completion with `body_format: "sse"` and `sse_chunk_count`. The audit assembler joins content, reasoning, tool-call arguments, choices, finish reasons, usage, and compatible fields from all chunks. Comments and `[DONE]` are not counted. A stream that cannot be unambiguously assembled, or is malformed, incomplete, failed, or error-bearing, remains one raw string for diagnosis. This audit-only normalization does not change client delivery; large SSE bodies also retain an original body-file link.

Stream audit records include events handed to the HTTP response, even if the
client closes immediately afterward; a held final event is not recorded. They
cannot prove that bytes reached the client over the network.

MCP endpoint: `http://HOST:${MCP_ENDPOINT_PORT}`

| Route | Type | Purpose |
|---|---|---|
| `/mcp` | POST | JSON-RPC methods: `initialize`, `ping`, `tools/list`, `tools/call` |
| `/health` | GET | Health check |

Redis:

- TCP `${REDIS_HOST}:${REDIS_PORT}` -> redis container `6379`

#### Validation checklist

Use these checks after install or after changing ports:

```bash
# listeners
ss -ltnp | egrep ':(8080|20082|21434|20001|6379|11434)\\b'

# public WebUI entrypoint
curl -s -o /dev/null -w 'webui_public:%{http_code}\n' http://127.0.0.1:${NGINX_HTTP_PORT}

# nginx -> webui backend proxy path (401 expected without auth cookie)
curl -s -o /dev/null -w 'webui_auth_me:%{http_code}\n' http://127.0.0.1:${NGINX_HTTP_PORT}/api/auth/me

# openaix
curl -s -o /dev/null -w 'openaix_health:%{http_code}\n' http://127.0.0.1:${OPENAIX_ENDPOINT_PORT}/health

# mcp health + ping
curl -s -o /dev/null -w 'mcp_health:%{http_code}\n' http://127.0.0.1:${MCP_ENDPOINT_PORT}/health
curl -s http://127.0.0.1:${MCP_ENDPOINT_PORT}/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'

# redis
redis-cli -h ${REDIS_HOST} -p ${REDIS_PORT} ping
```

### MCP test tools (included)

Default config exposes an MCP endpoint with two test tools:

- `search` -> worker `web_search` (Brave Web Search API)
- `fetch` -> worker `web_fetch` (Brave LLM Context API)
- `selftest` -> worker `selftest` (runtime health checks)
- `http_api` -> worker `http_api` (configured connector calls)

These tools require `BRAVE_APIKEY` (via `.env` and `config.json5` mapping).

`http_api` is wired by default in endpoint config, but the worker itself is disabled until configured.
To disable MCP exposure explicitly, remove `http_api` from `endpoints[].tools` where `id: "mcp"`.

The MCP endpoint can spend money and reach the network, so the shipped
configuration sets `endpoints[].require_auth: true` for it: a request must carry
a valid API token (`x-api-key` or `Authorization: Bearer`). Add one to
`users.items`. On a machine that is not reachable from outside, set
`require_auth: false` for that endpoint. The same flag protects the queue-depth
routes and the model lists of the other endpoints.

Quick checks:

```bash
curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search","arguments":{"query":"aidir"}}}'

curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search","arguments":{"query":"python asyncio task queue","count":5,"country":"US","search_lang":"en","freshness":"pm"}}}'

curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"fetch","arguments":{"url":"https://docs.python.org/3/library/asyncio.html","query":"python asyncio task group cancellation","maximum_number_of_tokens":4096,"maximum_number_of_urls":8}}}'

curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"selftest","arguments":{}}}'

curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"http_api","arguments":{"connector":"example_connector","operation":"list_topics","params":{"group_name":"example_group"}}}}'
```

---

## Usage examples

*(Coming soon)*

---

## Diagnostic commands

### Doctor

One command checks the configuration documents and the host, and repairs what can
be repaired mechanically. It runs even when aidir refuses to start because of an
invalid configuration, which is the case it exists for.

```bash
# Report only: configuration, aiset checkout, .env, directories, the store lock,
# venv, Docker, Redis, nginx, ports, Ollama, systemd
./doctor.sh

# Only the configuration documents; touches no container, port or network, so it
# is safe while aidir keeps running
./doctor.sh --config-only

# Safe repairs: clamp an out-of-range number, create missing directories
./doctor.sh --fix

# Also recreate containers and drop keys the descriptor does not declare
# (lossy: shown in the report before it is applied)
./doctor.sh --fix-all

# Machine-readable, for monitoring
./doctor.sh --json

# Every option, with its explanation, exit codes and fix classes
./doctor.sh --help
```

`doctor.sh` runs the doctor through `venv/bin/python core/app.py doctor` and
forwards every argument; it works from any directory. The long form is
`venv/bin/python core/app.py doctor`.

Every run ends with one explicit verdict:

```
RESULT: all checks passed                  green
RESULT: all checks passed, 2 warning(s)    amber
RESULT: 1 problem(s) remain                red
```

Colour is used only when stdout is a terminal; `--no-color` or `NO_COLOR=1`
disables it. After the checks the report lists the repairs it applied, the
repairs that **failed** with the command's own error, the repairs it skipped, and
a recommendation for everything still wrong (for example, restart Docker when it
cannot program a port, or reload aidir after a configuration repair).

For Redis the report includes the container state (`running`, `restarting`,
`exited (1)`, plus health) and its last log lines. A crash loop and a broken port
forward look identical from outside - both time out - and only the log or the
state tells them apart.

The Redis check separates four layers, because each has a different fix:

| Observation | Cause | Repair |
|---|---|---|
| connection refused, no container | the container is not running | start it |
| `redis inside the container: pong`, host still times out | the host port mapping is broken (WSL/Docker proxy) | restart Docker; with `--root` the doctor does it |
| `redis inside the container: not answering` | Redis is down or crash-looping | read the log; a volume permission error is the usual cause, and `--root` lets the doctor `chown` it |
| `address already in use` | a host process owns the port | free it, or move `REDIS_PORT` with `./install.sh` |

`--fix-all --root` therefore repairs the first three automatically: it starts
the container, fixes the volume ownership, recreates the container, or restarts
Docker, then polls because a restarted engine needs a moment.

A Redis failure distinguishes the two ways a container can lose its port:

- `address already in use` means a **host** process owns the port. The report names
  it (`docker-proxy (pid N)`, `redis-server (pid N)`, or "pid not visible"); the
  fix is to stop that owner, remove the container that owns a stale proxy, or move
  `REDIS_PORT` with `./install.sh`. Restarting Docker is recommended only when the
  proxy has no owning container.
- a connectivity/iptables/proxy error with a free port is a Docker networking
  failure, and then restarting Docker (and `wsl --shutdown` on WSL) is right.

When a foreign process holds the port, `--fix-all` does not destroy the container:
recreating it cannot succeed and the container may still be usable.

If aidir itself is in a **restart loop** (systemd `activating/auto-restart`), the
report shows the unit scope, its state and the restart count, and says so instead
of claiming the service is running. `--fix-all` stops the unit before repairing
the dependencies and starts it again at the end - but only if nothing else is
still failing, because restarting it earlier would rebuild the same loop. Without
`--fix-all` the report prints the `systemctl stop` command to run first.

Exit codes: `0` healthy or warnings only, `1` failures remain, `2` repaired but
issues remain. The file is written only when the repairs make it fully valid; a
partial repair of an invalid file is reported, not stored.

`--root` allows the privileged repairs (start the Docker daemon, restart the
unit) and prompts for a password once; without it the exact `sudo` command is
printed. `--dry-run` shows the plan and writes nothing. `./doctor.sh --help`
lists every option.

The doctor is safe to run while aidir is running:

- configuration reads and the repair write go through the same store lock and
  revision check as any other write, so a concurrent write is reported as
  `skipped` instead of being overwritten;
- ports already held by the running process are recognised as its own, not as a
  conflict;
- a repaired configuration is **not** applied by the running process: reload it
  (`systemctl --user reload aidir`, SIGHUP) or restart. The report says so;
- reinstalling the virtual environment is refused while the service runs, because
  replacing packages under a live process is unsafe;
- `--fix-all` may recreate Redis or nginx; the running process notices and
  reconnects, and the report says that before the change.

The service logs a one-line `doctor:` summary at every start, before the listeners
bind, and prints the two-line hint that points at `--help` and `doctor`.

### Service management

```bash
# Status
systemctl --user status aidir

# Restart
systemctl --user restart aidir

# After changing systemd timeout defaults in install.sh, re-run install.sh once
# to regenerate the unit with TimeoutStopSec=120.

# Reload config (no restart, sends SIGHUP)
systemctl --user reload aidir

# View service logs
journalctl --user -u aidir -f
```

### Docker / infrastructure

```bash
# Container status
docker compose ps

# Redis shell
docker exec -it aidir_redis redis-cli

# Restart only Redis
docker compose restart redis

# View nginx logs
docker logs aidir_nginx -f
```

### Health checks

```bash
# Ollama endpoint health
curl -s http://localhost:21434/health

# WebUI via nginx (public)
curl -s http://localhost:8080

# WebUI backend direct (local service)
curl -s -o /dev/null -w 'status:%{http_code}\n' http://localhost:20082/api/auth/me || echo "check WEBUI_PORT / service status"

# Redis ping
docker exec aidir_redis redis-cli ping

# Check task queue length (agent type)
docker exec aidir_redis redis-cli ZCARD aidir1:queue:agent
```

### Test requests

```bash
# Basic chat request (non-streaming)
curl http://localhost:21434/api/chat \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3",
    "messages": [{"role": "user", "content": "Hello, what is 2+2?"}],
    "stream": false
  }'

# Streaming chat
curl http://localhost:21434/api/chat \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3",
    "messages": [{"role": "user", "content": "Count to 5."}],
    "stream": true
  }'

# Anthropic Messages request
curl http://localhost:21435/v1/messages \
  -H "x-api-key: $AIDIR_API_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude",
    "max_tokens": 256,
    "messages": [{"role": "user", "content": "Hello"}]
  }'

# Explicit worker selection (extended syntax)
curl http://localhost:21434/api/chat \
  -H "Content-Type: application/json" \
  -d '{
    "worker": "call_ollama",
    "messages": [{"role": "user", "content": "Hello"}],
    "stream": false
  }'
```

### Troubleshooting Brave tools

If MCP `search`/`fetch` tools fail, check these common cases first:

- `MISSING_API_KEY`: `BRAVE_APIKEY` is not set in `.env` (or `workers.items.web_* .apiKey` is missing).
- `BRAVE_HTTP_ERROR 401/403`: invalid API key or subscription issue.
- `BRAVE_HTTP_ERROR 429`: rate limit exceeded; retry with backoff.
- `BRAVE_REQUEST_FAILED`: network/DNS/timeout issue when connecting to `api.search.brave.com`.

Quick diagnostics:

```bash
# Check env key presence (masked output)
grep '^BRAVE_APIKEY=' .env | sed 's/=.*/=<set>/'

# Check effective worker config contains brave + apiKey placeholder
grep -n '"web_search"\|"web_fetch"\|"provider"\|"apiKey"' config.json5

# Run selftest over MCP (includes brave_web_search_api check)
curl http://127.0.0.1:20001/mcp \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":91,"method":"tools/call","params":{"name":"selftest","arguments":{}}}'
```

### Log files

```
logs/all.log        — combined log for all subsystems
logs/system.log     — core system events
logs/worker.log     — worker execution events
logs/http.log       — endpoint request/response events
logs/webui.log      — WebUI backend events
```

```bash
# Tail combined log
tail -f logs/all.log

# Filter errors only
grep '\[ERROR\]\|\[CRIT\]\|\[EMERG\]' logs/all.log
```
