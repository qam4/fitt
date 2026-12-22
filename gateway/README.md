# FITT Gateway

OpenAI-compatible HTTP gateway that routes chat-completion requests
between local Ollama models and cloud providers (OpenRouter primary,
Anthropic optional) based on an alias the client asks for.

- **Clients ask for aliases**, never concrete model IDs. The gateway
  resolves each alias to a model + optional fallback at request time.
- **Auth by Bearer token** on every `/v1/*` endpoint except discovery.
- **One daemon, many interfaces**: IDE (VS Code + Continue / Cursor /
  Kiro), Telegram (later), Open WebUI (later), curl.

## Install

Follow [`../docs/quickstart.md`](../docs/quickstart.md). Start to
finish from any Docker host. This README is the *reference* for
when you already have the gateway running.

## Running locally during development

Requires [uv](https://docs.astral.sh/uv/) on PATH. Install it:

```powershell
# Windows
winget install --id=astral-sh.uv -e
```

```bash
# macOS
brew install uv
```

```bash
# Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then, from the `gateway/` directory:

```bash
uv sync                     # first run: ~30 seconds; after: instant
uv run pytest               # run the test suite
uv run python -m gateway    # start the gateway in the foreground
```

Running the gateway locally still reads `$FITT_HOME/config.yaml`
and `$FITT_HOME/secrets.yaml`, so the quickstart's Part A config
steps apply whether you run via Docker or natively.

## Running the whole hub in Docker (on your laptop)

The same compose file that runs on the NAS runs on your laptop.
Useful for catching container-specific bugs (permissions,
networking, base-image issues) before they hit production. Also
the fastest way to iterate with hot reload.

```powershell
# one-time setup at repo root:
cp .env.example .env
# edit .env: set FITT_HOME to a local path, paste bearer token

cp docker-compose.override.yml.example docker-compose.override.yml
# (optional) enables uvicorn --reload + source bind-mount

docker compose up -d
docker compose logs -f gateway
```

With the override file in place, saving `gateway/src/**.py`
triggers uvicorn reload inside the container within ~1 second.
Telegram-bot source is also bind-mounted but the bot doesn't
support live reload, so run `docker compose restart telegram-bot`
after editing its source.

Dependency changes (`pyproject.toml` edits) require a rebuild:
`docker compose build gateway` (or `telegram-bot`), then
`docker compose up -d <service>`.

## Running the `fitt` CLI

Inside the repo:

```powershell
cd gateway
uv run fitt status          # aliases + current reachability
uv run fitt cost            # MTD spend from gateway.log
uv run fitt config check    # validate config + secrets without starting
```

Or install `fitt` as a global tool so you can run it from anywhere:

```powershell
cd gateway
uv tool install --editable .
fitt status   # works from any shell, any directory
```

Re-run `uv tool install --editable .` after `git pull` to refresh.

## Configuration

Config lives in **`~/.fitt/config.yaml`** (non-secret) and
**`~/.fitt/secrets.yaml`** (secret). The repo ships `.example`
templates under `configs/`; real values never land in git.

### `config.yaml` structure

```yaml
server:
  host: 0.0.0.0
  port: 8421
  log_level: info
  log_bodies: false          # set true to log prompt/response bodies

aliases:
  fitt-default: <model-id>   # local, everyday coding
  fitt-smart:   <model-id>   # cloud, hard turns
  fitt-fast:    <model-id>   # local, cheap helpers

# Phase 4.9: per-call upstream timeout in seconds. Passed verbatim
# to litellm.acompletion(timeout=...) for every dispatched request.
# When this fires, the gateway returns 503 with
# error.type="upstream_silent" and the bot translates that to a
# clear user-facing message. INVARIANT: the bot's HTTP read-timeout
# (_STREAM_TIMEOUT_S in telegram-bot/src/.../gateway_client.py)
# MUST be strictly greater than this value, or the bot disconnects
# before the gateway can return its structured error.
upstream_timeout_secs: 300

models:
  - id: <string>
    backend: openrouter | anthropic | ollama | openai
    model:   <upstream model name, LiteLLM convention>
    endpoint: <URL>          # required for ollama and openai
    cost_per_mtok_in:  <USD>
    cost_per_mtok_out: <USD>
    fallback: <another model id, optional>

logging:
  # dir defaults to $FITT_HOME/logs; absolute path override only.
  retention_days: 30
```

The `openai` backend is the generic OpenAI-compatible dispatcher:
use it for Nvidia Build, Groq, Together, Fireworks, LM Studio, a
local vLLM server, llama.cpp's `llama-server`, and anything else that
speaks the OpenAI schema. It requires `endpoint` and picks up its API
key from `secrets.api_keys.<model-id>` (below). Local engines other
than Ollama: [quickstart, Other inference engines](../docs/quickstart.md#other-inference-engines-optional).

**Client discipline:** the `model` field of a chat-completion request
MUST be one of the `aliases` keys. Concrete names like
`qwen2.5-coder:14b` are rejected with 400. This is what keeps
"models are configuration, not architecture" enforceable.

### Memory and skills

The `memory:` block controls identity injection, conversation
history retention, lessons (operator corrections), and the
skills loader. Defaults are sane; the keys most operators touch:

```yaml
memory:
  enabled: true
  max_history_chars: 24000      # context budget for history
  history_max_days: 90          # pruner deletes older sessions
  max_lessons: 50               # ceiling for the lessons store

  # Phase 4.10 — skills loader
  skills_dir: skills/           # walked at boot for SKILL.md files
  skills_enabled: true          # set false to omit the [Skills available] block
```

`skills_dir` is resolved relative to `$FITT_HOME` (default
`$FITT_HOME/skills`) and supports `~` expansion. Operator drops
a `SKILL.md` into a subdirectory; the loader picks it up at the
next gateway restart and the agent sees it in the
`[Skills available]` system-prompt block. See
`docs/quickstart.md` "Adding a skill" for the operator
workflow and the edit-vs-restart matrix.

### Web search (Phase 4.11)

The agent has a `web_search(query, limit=5)` tool that returns
a structured list of `{title, url, snippet}` results. The
backend that serves the tool is selected by config:

```yaml
web:
  search_backend: ddgs            # only provider in v1
```

`ddgs` is DuckDuckGo via the [`ddgs`](https://pypi.org/project/ddgs/)
PyPI package — no API key required. The tool name and its JSON
schema are stable across providers; switching to a future
backend (SearXNG, Brave-free, Exa) is a config change, not a
client change.

Provider implementations live under
`gateway/src/gateway/tools/web_providers/`. Each provider is
one file that registers itself with the module-level
`WEB_SEARCH_REGISTRY` at import time and inherits from the
`WebSearchProvider` ABC. Adding a new provider is a single
file plus the `web.search_backend` flip; no dispatcher or tool
changes needed.

If the configured backend isn't registered (typo, package
missing), the gateway starts and `web_search` calls return a
structured error naming the available backends. A non-string
`web.search_backend` value fails Pydantic validation at boot
and exits the gateway non-zero — same posture as
`memory.skills_dir`.

### `secrets.yaml` structure

```yaml
allowed_tokens:
  - name: personal
    token: <32+ random chars>   # clients send: Authorization: Bearer <this>

openrouter_api_key: sk-or-v1-...

# Optional; uncomment if you enable the `claude-...-direct` model.
# anthropic_api_key: sk-ant-...

# Per-model keys for `backend: openai` entries (Nvidia Build, Groq,
# Together, ...). Map key = the model's `id`; value = that provider's
# API key. Local endpoints that don't need auth can be omitted.
# api_keys:
#   nvidia-minimax-m2: nvapi-...

# Reserved for Phase 3.
# telegram:
#   bot_token: 123456:ABC-...
#   allowlist_user_ids:
#     - 123456789
```

Refuses to load if group/world-readable on POSIX. On Windows, see
the `icacls` command in the quickstart.

## HTTP API

### `POST /v1/chat/completions` (auth required)

OpenAI-compatible. Forward any request body that Claude or GPT would
accept; the gateway strips `model`, resolves it to an alias, and
forwards the rest to the configured backend via LiteLLM.

**Request:**

```json
{
  "model": "fitt-smart",
  "messages": [{"role": "user", "content": "Hello"}],
  "stream": false,
  "temperature": 0.7
}
```

**Response headers:**

| Header              | Meaning                                              |
|---------------------|------------------------------------------------------|
| `X-FITT-Alias`      | The alias the client asked for.                      |
| `X-FITT-Backend`    | The actual backend that served the request (e.g. `openrouter:anthropic/claude-sonnet-4.5` or `ollama:http://laptop:11434`). |
| `X-FITT-Fallback`   | Present and `1` if the primary was down and fallback was used. |

**Streaming:** set `stream: true`. The response is `text/event-stream`
with standard OpenAI chunk shapes. If the upstream stream fails
mid-response, the gateway emits a `[ERROR]` SSE event rather than
silently truncating.

### `GET /v1/models` (no auth)

OpenAI-compatible model listing with FITT extensions:

```json
{
  "object": "list",
  "data": [
    {
      "id": "fitt-smart",
      "object": "model",
      "created": 1777497338,
      "owned_by": "fitt",
      "fitt_backend": "openrouter",
      "fitt_resolved_model": "anthropic/claude-sonnet-4.5",
      "fitt_fallback": null
    }
  ]
}
```

### `GET /health` (no auth)

`{"status": "ok"}` while the process is alive.

### `GET /ready` (no auth)

Probes every alias's primary + fallback. Returns 200 when every alias
has at least one reachable backend, 503 otherwise with the list of
failing aliases. The per-model reachability check (`GET /api/tags`
for Ollama, `GET /v1/models` for cloud — no inference, ~2.5s budget)
lives in `gateway/reachability.py` and is shared with the alias probe
(Phase 7.6): when a probe canary times out, it runs this same ping to
tell "slow / cold-loading" from "host down".

### `POST /v1/eval/<alias>` (auth required)

Runs the on-demand eval suite against one alias and returns a JSON
summary (pass/fail counts, per-case detail, rendered markdown).
`?suite=` selects `default` (FITT's own tool shape), `coding`
(router-mode coding-agent prompt + read/edit/glob/shell tools), or
`realistic` (default cases under FITT's live injected system prompt).
Persists a report under `$FITT_HOME/eval/`. 404 for an unknown alias,
400 for an unknown suite.

### `POST /v1/probe/<alias>` (auth required)

Runs the boot-time tool-call canary against one alias on demand and
returns its `ProbeResult` as JSON (status, latency, reachability,
narrated-reply preview). The per-alias companion to the boot batch:
when debugging one binding it gets the backend to itself, so it
returns a clean single result without disturbing siblings or waiting
for a full sweep. Updates the dashboard's last-probe view. 404 for an
unknown alias. The probe never raises — a dispatch failure is a
classified status in the 200 body, not an HTTP error.

#### Dispatch-outcome taxonomy (Phase 7.6)

The chat path, the probe, and the eval all classify a failed model
dispatch with one shared vocabulary (`gateway/dispatch_outcome.py`),
so one word means one thing everywhere:

| Status | Meaning |
|---|---|
| `upstream_silent` | Timed out. For local Ollama this usually means the model is cold-loading or queuing for VRAM, not that the host is down. |
| `unreachable` | Confirmed can't-connect — a timeout whose reachability ping also failed. Probe/eval only (the chat path lumps connection failures into `upstream_server_error`). |
| `upstream_rate_limited` | 429/529 from upstream. |
| `upstream_client_error` | Other 4xx (auth, bad request). |
| `upstream_server_error` | 5xx, transport failures, DNS — the catch-all. |
| `empty_reply` | Dispatch *succeeded* but the model returned nothing and called nothing — a model-behavior anomaly, not a transport problem. |

Two timeout knobs stay separate on purpose: the reachability ping
uses ~2.5s (a liveness check); the inference canary keeps its longer
`boot_probe_timeout_s` (model cold-load + generation). They measure
different things.

When `probe_all_aliases` runs (boot or re-probe-all), aliases that
resolve to the **same endpoint** are probed **sequentially** — one
model gets the GPU at a time — while distinct endpoints run
concurrently. This stops the self-inflicted concurrent-VRAM timeouts
(see `docs/observed-issues.md`, 2026-05-28).

## Dashboard

A small read-only operator UI lives at `/dashboard/`. Reach it from
any browser on the tailnet:

```
http://<hub>:8421/dashboard/
```

### Logging in

The dashboard is gated by the same Bearer tokens as `/v1/*`, but
adds a browser-friendly cookie path on top:

1. Open `/dashboard/` — unauthenticated requests redirect to
   `/dashboard/login`.
2. Paste any of the bearer tokens from `secrets.yaml::allowed_tokens`.
3. The form sets a 24-hour HTTP-only cookie signed with a key at
   `$FITT_HOME/dashboard.key` (0600, generated on first use).
4. `/dashboard/logout` clears the cookie.

Tools that prefer a header can keep using
`Authorization: Bearer <token>` against any `/dashboard/*` route —
the cookie path is purely for the browser.

### Views

| Route | Purpose |
|---|---|
| `/dashboard/` | Overview — "is FITT okay?" snapshot, alias status pips, subsystem cards. Refreshes every 30s. |
| `/dashboard/aliases` | Per-binding index — pip (green/amber/red), model, backend, endpoint, context window, a compact probe summary, last eval. A lean table; click an alias for full detail. |
| `/dashboard/alias/<id>` | Unified per-alias page (Phase 7.6) — config + endpoint + "shares this endpoint with X, Y", full probe detail (status, latency, reachability, narrated-reply preview), the three eval suites, context window, 24h dispatches. Action buttons: per-suite "run eval" and "re-probe this alias". (`/dashboard/eval/<id>` redirects here.) |
| `/dashboard/turns` | Per-session turn browser. The traceability centerpiece; click any turn to see the full dispatched message list, response, tool calls, and prompt fill. |
| `/dashboard/turns/<session>/<turn_id>` | Direct link to a captured turn's detail. Useful for "why did this Telegram reply look weird?" — open it from `X-FITT-Turn-Id` on the response header. |
| `/dashboard/tools` | Registered tools, default approval bucket, last invocation. |
| `/dashboard/cron` | Scheduled jobs (read-only; edit via `fitt cron` CLI). |
| `/dashboard/audit` | Audit log tail with `?tool=<name>` filter. |
| `/dashboard/health` | Same data as `/v1/status`. |
| `/dashboard/gaps` | Capability-gap log, ranked by frequency — the next-tool-to-build backlog. |

### What it doesn't do

Phase 7 ships a v0 dashboard. By design:

- **Read-only.** Editing config, secrets, projects, cron, identity,
  or lessons through the UI is a follow-up. The CLI stays
  authoritative.
- **No chat surface.** Telegram and Open WebUI cover that. Adding a
  third would clutter the operator pane.
- **Tailscale-only by default.** The gateway's bind posture
  applies; if you expose it publicly, layer your own reverse proxy.
- **Single-operator.** Per-user authorization is a follow-up.

## Failure handling

| Upstream behavior                      | Gateway response                                  |
|----------------------------------------|---------------------------------------------------|
| 200 stream                             | Passthrough as SSE                                |
| 200 non-stream                         | Passthrough as JSON                               |
| Connection refused / timeout (primary) | Try fallback once; log failover                   |
| Connection refused / timeout (both)    | 503 + body listing attempted backends             |
| HTTP 429 (rate limited)                | 503 + `Retry-After` header                        |
| HTTP 529 (vendor overloaded)           | 503 + `Retry-After: 30`                           |
| HTTP 4xx (other)                       | Pass through with same status                     |
| HTTP 5xx (other)                       | 502 + body preserving upstream message            |
| Mid-stream connection drop             | SSE stream ends with `[ERROR]` event              |
| Unknown alias                          | 400 + body listing available aliases              |
| Concrete model id instead of alias     | 400 + body explaining alias requirement           |
| Invalid / missing Bearer token         | 401 (no backend call)                             |

## Environment variables

| Variable              | Purpose                                               |
|-----------------------|-------------------------------------------------------|
| `FITT_HOME`           | Override `~/.fitt`. Used by tests, Docker, and the service install. |
| `FITT_CONFIG_PATH`    | Override the config file location.                    |
| `FITT_SECRETS_PATH`   | Override the secrets file location.                   |

In the Docker compose path (which is the recommended install),
`FITT_HOME` is set to `/fitt` inside the container and bind-mounted
to whatever path you put in `.env` on the host (e.g.
`/share/Public/fitt` on a QNAP). `FITT_CONFIG_PATH` and
`FITT_SECRETS_PATH` are set explicitly in `docker-compose.yml` so
the container doesn't guess.

The legacy Windows service installer sets `FITT_HOME` to
`%USERPROFILE%\.fitt` explicitly so the service reads the right
files regardless of how Windows spawns the process.

## Troubleshooting

### Quick sanity check for the Docker hub

When something's off with a compose-based install, run the smoke
script at the repo root:

```bash
scripts/smoke-compose.sh
```

It builds the gateway image, starts it against a throwaway
config, hits `/health` and `/v1/models`, and tears down. If that
passes, the image is fine and the issue is in your real config or
environment. If it fails, the build or the entrypoint is broken
and the rest of the troubleshooting below won't help until you
fix that first.

### Docker: container exits immediately after `docker compose up`

Three causes in order of likelihood:

1. **`secrets.yaml` permissions are too open.** The gateway
   refuses to load on POSIX if the file is group or world
   readable. Logs will show `SecretsPermissionError`. Fix:
   ```bash
   chmod 0600 "$FITT_HOME/secrets.yaml"
   docker compose restart gateway
   ```

2. **UID/GID mismatch on the bind mount.** The container runs as
   `PUID:PGID` from `.env` (default `1000:1000`). If `$FITT_HOME`
   on the host is owned by a different uid/gid, the gateway can
   write logs but not session history (or vice versa). Logs will
   show `PermissionError`. Fix: either `chown -R $PUID:$PGID
   $FITT_HOME` on the host, or change `PUID`/`PGID` in `.env` to
   match the host owner.

3. **Invalid `config.yaml` or `secrets.yaml`.** Logs will show
   `ConfigError` with the specific validation failure. Fix the
   file and `docker compose restart gateway`.

Read the logs:
```bash
# stdout/stderr the container emitted (includes startup banners).
docker compose logs --tail=50 gateway

# Structured JSON on disk, separate per service.
tail -n 50 "$FITT_HOME/logs/gateway.log"
tail -n 50 "$FITT_HOME/logs/telegram-bot.log"
```

The gateway and the telegram bot each write to their own file
under `$FITT_HOME/logs/`. Daily rotation; backups kept for
`logging.retention_days` (30 by default).

### `uv sync` fails with a network error

uv downloads Python + dependency wheels from the internet on first
run. Corporate proxies, flaky Wi-Fi, or a stale DNS cache can break
this. Retry, or set `UV_HTTP_TIMEOUT=120`.

### `install-service.ps1` says "Expected Python at gateway\.venv\Scripts\python.exe"

The venv hasn't been created. Either:

```powershell
cd gateway
uv sync
```

or re-run the install script with `-SetupVenv` so it runs `uv sync`
for you.

### The gateway says "secrets.yaml not found"

You haven't copied the templates into `~/.fitt/`. See the quickstart.

### `Get-Service FITTGateway` shows the service running but curl /health hangs

Firewall rule likely wrong. Run:

```powershell
Get-NetFirewallRule -DisplayName 'FITT Gateway (Private only)' | Format-List
netstat -an | findstr :8421
```

- The firewall rule should exist and target Private profile.
- `netstat` should show `0.0.0.0:8421` in LISTENING state.

If Windows thinks Tailscale's network is Public, change it in
Settings -> Network -> Tailscale -> Set as Private.

### 401 Unauthorized from my IDE

Four likely causes, check in order:

1. IDE config is missing the `Authorization: Bearer <token>` header
   entirely. In Continue, the "API key" field sets this.
2. Token in the IDE doesn't match any `allowed_tokens.token` in
   `secrets.yaml`.
3. You edited `secrets.yaml` but didn't restart the gateway.
   Windows service: `Restart-Service FITTGateway`.
4. Trailing whitespace in the token. Regenerate with
   `uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`.

### /ready returns 503 with "fitt-default" failing

The laptop's Ollama isn't reachable from the desktop. Check:

1. Laptop is awake and Tailscale is connected:
   `tailscale ping <laptop-name>`.
2. Ollama is running on the laptop:
   `curl http://<laptop-tailscale-ip>:11434/api/tags` from the
   desktop should return JSON.
3. If step 2 fails: the laptop hasn't picked up
   `OLLAMA_HOST=0.0.0.0`. Quit Ollama from the tray and restart it
   after setting the env var. A timeout instead can be the firewall
   rule not listing the desktop's address (quickstart, Step 9).
4. Endpoint in `config.yaml` matches the laptop's actual Tailscale IP.

### `PermissionError: [Errno 13]` on secrets.yaml

The ACL on `secrets.yaml` ended up wrong. Reset:

```powershell
icacls "$env:USERPROFILE\.fitt\secrets.yaml" /reset
icacls "$env:USERPROFILE\.fitt\secrets.yaml" /inheritance:r /grant:r "$($env:USERNAME):F"
```

### Streaming responses appear garbled or delayed in the IDE

Your client needs to enable streaming for the model. In Continue,
`streaming: true` in the model config. Cursor does this automatically.

### `fitt cost` shows $0 even though I used the cloud alias

Token counts come from the upstream provider's usage data. Some
providers return it only at end-of-stream, which Phase 1 doesn't
fully wire up for streaming responses - the non-streaming path is
accurate, but streaming responses may log `cost_usd: 0`. Known
Phase 1 limitation tracked in the roadmap.

### The gateway starts but a few seconds later the service stops

NSSM crash-loop protection. Check `~/.fitt/logs/service.stderr.log`
and `~/.fitt/logs/gateway.log` for the underlying error. Common:
missing `openrouter_api_key`, invalid YAML, port 8421 already bound.

### How do I update the gateway without losing my config?

```powershell
cd fitt
git pull
cd gateway
uv sync
Restart-Service FITTGateway
```

`~/.fitt/` is outside the repo and unaffected.

## Architecture

See [`../.kiro/specs/phase1-gateway/design.md`](../.kiro/specs/phase1-gateway/design.md)
for the full design document: architecture diagram, module breakdown,
design decisions with rationale, correctness properties, and the
testing strategy.

## Tools (Phase 4)

The gateway can execute tools on the model's behalf as part of a
chat turn. A turn looks like:

1. Client sends `/v1/chat/completions` with `tool_choice: "auto"`
   (any truthy value is fine — its presence opts in).
2. Gateway injects a `[Capabilities]` block into the system
   prompt and appends its registered tools to the `tools` array
   the upstream model sees.
3. Model returns one or more `tool_calls`. The gateway executes
   each one, adds the result as a `role: "tool"` message, and
   re-dispatches to the same model.
4. Loop terminates when the model returns text (no tool call),
   or at an iteration cap of 10, whichever comes first.

Non-tool-capable chat (no `tool_choice`) flows through the
original streaming passthrough unchanged.

### Tool surface (today)

| Name                  | What it does                                          | Default approval |
|-----------------------|-------------------------------------------------------|------------------|
| `list_capabilities`   | Returns the registered tool list as JSON.             | `auto`           |
| `spec_list` / `spec_read` / `spec_next_task` / `spec_mark_task` | Walk and update `.kiro/specs/` markdown. | `auto`           |
| `read_file` / `list_directory` / `grep_repo` / `glob_search` | Read-only project filesystem access.        | `auto`           |
| `git_status` / `git_diff` | Read-only git inspection.                         | `auto`           |
| `write_file` / `edit_file` / `git_commit` | Mutating file and VCS ops.            | `ask`            |
| `run_tests`           | Run the project's `test_command`.                     | `ask`            |
| `http_get`            | Gateway-local HTTP GET. Honours `deny_hosts`.         | `auto`           |
| `web_search`          | DuckDuckGo (or other configured backend) search.      | `auto`           |
| `mcp.<server>.<tool>` | Any tool exposed by a configured MCP server.          | `ask`            |

Every tool call is recorded in the audit log (see below),
including rejected and errored ones.

### Project registry

Tools that touch a filesystem take a `project` argument that
looks up a **project registry** entry at
`$FITT_HOME/projects.yaml`. Each entry has:

- `name` — stable identifier the model uses in tool calls.
- `path` — absolute filesystem path on the *execution host*.
- `ssh_host` — empty for hub-local; otherwise `<user>@<host>`
  (typically a Tailscale name) so the execution backend
  dispatches the shell command over SSH.
- `test_command` / `build_command` — optional, used by
  `run_tests` and `run_build`.

Add a project with the CLI:

```bash
docker compose exec gateway fitt project add myproject \
    --path /home/fred/myproject \
    --ssh-host laptop.tailnet \
    --test-command "uv run pytest -q"
```

List and inspect:

```bash
docker compose exec gateway fitt project list
docker compose exec gateway fitt project show myproject
```

The registry is re-read on every request, so CLI edits are
visible without a restart.

### Execution backend (SSH)

The `ExecutionBackend` dispatches every shell command. If a
project has `ssh_host` set, the backend wraps the command as
`ssh -i <key> -o BatchMode=yes ... <host> 'cd <path> && <cmd>'`
and runs it from the hub. Otherwise the command runs locally in
the project's directory.

The gateway generates an SSH identity on first boot at
`$FITT_HOME/ssh/id_ed25519` (idempotent; existing keys are
preserved). Print the public key:

```bash
docker compose exec gateway fitt ssh pubkey
```

Authorize it on each satellite via the satellite-OS-specific
steps in [`../docs/quickstart.md`](../docs/quickstart.md) Part D.
Confirm reachability with:

```bash
docker compose exec gateway fitt ssh test user@host --command "uname -a && pwd"
```

### Approval model

Every tool call resolves to one of four **approval buckets**:

- `auto` — run immediately.
- `ask` — send an approval prompt to the tagged client (today:
  the Telegram bot's inline keyboard). User taps approve / reject
  / trust-session.
- `trust_session` — auto-approve this tool for the remainder of
  the current session. Default: off; clients opt in per-call.
- `block` — refuse outright with a message back to the model.

Precedence for resolving a tool's bucket:

1. A hardcoded **deny list** short-circuits to `block` for
   commands that match any pattern (e.g. `rm -rf /`,
   `git push --force`, `DROP DATABASE`, fork bombs). See
   `gateway/tools/deny_list.py` for the complete list and the
   rationale per pattern.
2. Per-session trust (if set).
3. Per-client overrides from `config.yaml`'s `tools:` section
   (e.g. `ide` gets `auto` for `write_file` during pair
   programming, `telegram` keeps `ask`).
4. The tool's `default_bucket`.

The approval prompt is polled from the Telegram bot on a
500 ms cycle via `GET /v1/approvals/pending`; decisions come
back via `POST /v1/approvals/{id}/decide`. A 45-second default
timeout on pending approvals matches the bot's HTTP-client
timeout. Configurable via `tools.approval_timeout_secs`. See
the Phase 4 spec for the push-channel design that replaces this
timeout-bounded shape in Phase 4.5.

### Audit log

Every tool call appends one HMAC-chained JSONL entry to
`$FITT_HOME/audit.jsonl`. The chain makes mid-log tampering
detectable:

```bash
docker compose exec gateway fitt audit verify
#=> ok — 14 entries verified

docker compose exec gateway fitt audit tail --tool write_file --since 1h
docker compose exec gateway fitt audit tail --session probe
```

The HMAC key lives at `$FITT_HOME/audit.key` (0600 perms on
POSIX, generated lazily on first append). Keep it out of
backups that touch adversarial environments; leaking it doesn't
enable forgery on existing entries but does on new ones.

Redaction: values matching known secret shapes (`sk-...`,
`ghp_...`, JWTs, keys named `api_key`) are replaced with
`<redacted>` before the entry is hashed, so the log stays
useful in support threads.

### MCP

The gateway can spawn one or more MCP (Model Context Protocol)
servers as subprocesses and expose their tools through the same
tool-forwarding path. Tool names are prefixed
`mcp.<server>.<tool>` so collisions with inline tools aren't
possible. Configure in `config.yaml`:

```yaml
mcp_servers:
  - name: fs
    command: uvx
    args: ["awslabs.mcp-filesystem-server@latest"]
    env: {}
```

Supervision: on crash, the manager retries with exponential
backoff (1 → 16 s) and gives up after 5 consecutive failures.
Inspect and restart:

```bash
docker compose exec gateway fitt mcp list
docker compose exec gateway fitt mcp restart fs
```

### Capability awareness

The model sees a short `[Capabilities]` block at the top of
every system prompt listing the live tools. When a user asks
for something the model can't do, we prompt it to reply in the
exact form:

> I'd need a tool to `<action>`. Consider adding `<suggestion>`.

Those replies are parsed and appended to
`$FITT_HOME/capability_gaps.log`. Ranked summary:

```bash
docker compose exec gateway fitt capability-gaps
```

The ranked list is the natural backlog for which tool to build
next.

### Tool forwarding and IDE clients

A client's own tools (e.g. Continue's Agent-mode toolkit) are
preserved and listed *first* in the upstream `tools` array so
client-owned names take precedence on lookup. FITT's own tools
are appended behind them. When the model calls a FITT-owned
name, the gateway executes locally and returns the result to
the model. When the model calls a client-owned name that FITT
doesn't know about, the gateway today returns a structured
"not registered" tool result so the model can retry. Full
forward-back-to-client behaviour is tracked in the Phase 4
spec.
