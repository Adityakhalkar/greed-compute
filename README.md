# greed-compute

A stateful Python sandbox for AI agents. An agent opens a session, runs code in it step by step, and keeps its variables, imports and files between calls, the way a person works in a notebook. Sessions can be checkpointed and restored later, and every run happens inside an [nsjail](https://github.com/google/nsjail) jail.

The server is written in Rust (Axum + Tokio). Each session is a long-lived Python worker process.

## What it does

- **Stateful sessions.** Variables, imports and files persist across `execute` calls until the session expires (15 min default, renewed on activity, max 1 h).
- **Checkpoints.** Save a session's state (pickled with `dill`), restore it into another session, or start a new session straight from a checkpoint. Swarms use the same mechanism to clone one prepared session into many workers. A session that ran code gets an automatic checkpoint when it expires, if the key has storage left.
- **Model-friendly output.** Each execution returns raw `stdout`, `result`, `plots` (base64 PNG) and `html` (DataFrames), plus a short `summary` meant for the model: trimmed output, DataFrame shape and first rows, short traceback. The MCP endpoint sends the summary and the plots as image blocks, not giant text blobs.
- **Templates and warm pools.** `data-science`, `machine-learning`, `web-scraping` or `blank`. Workers are pre-started so a new session is ready fast.
- **Background jobs.** Run long code asynchronously, poll the job or get a webhook.
- **Swarms.** Fan a `map_fn` out over a list of inputs in parallel sessions, with an optional `reduce_fn`.
- **Shared workspaces.** A persistent runtime several API keys can execute in.
- **MCP server built in.** `POST /v1/mcp` speaks MCP over HTTP, so Claude Code, Cursor and other MCP clients can use it directly.
- **Plans and limits.** Per-key rate limits, daily execution caps, concurrent session caps and checkpoint storage quotas. Stripe checkout and GitHub OAuth are wired in but optional.

## Sandbox

Every worker runs under nsjail with:

- read-only system mounts and its own writable workspace
- its own uid per worker
- address-space and CPU-time limits (`GREED_SESSION_CPU_SECONDS`)
- sessions tied to the API key that created them (ownership is checked on every REST and MCP call)
- `pip install` done on the host side, wheels only, into the session's own directory
- symlink-safe file reads and writes

The server refuses to start if the nsjail self-test fails. For local development on a Mac, where nsjail doesn't exist, set `GREED_ALLOW_UNSANDBOXED=1`. Never do that on a server.

CI runs the full end-to-end suite, jail escape probes included, on `ubuntu-24.04-arm` (`bench/e2e_server.py`, `bench/jail_escape.py`).

## Quick start (API)

All endpoints are under `/v1` and take an `x-api-key` header.

```bash
API=https://your-server
KEY=gc_...

# 1. Open a session
curl -s $API/v1/session/create -H "x-api-key: $KEY" \
  -H 'content-type: application/json' \
  -d '{"template": "data-science"}'
# → {"session_id": "…", "expires_at": …}

# 2. Run code. State carries over between calls.
curl -s $API/v1/session/$SID/execute -H "x-api-key: $KEY" \
  -H 'content-type: application/json' \
  -d '{"code": "import pandas as pd\ndf = pd.DataFrame({\"x\": range(10)})"}'

curl -s $API/v1/session/$SID/execute -H "x-api-key: $KEY" \
  -H 'content-type: application/json' \
  -d '{"code": "df.x.sum()"}'
# → {"stdout": "", "result": "45", "error": null, "summary": "45", "plots": [], …}

# 3. Save it, close it, bring it back later
curl -s -X POST $API/v1/session/$SID/checkpoint -H "x-api-key: $KEY" \
  -H 'content-type: application/json' -d '{"name": "after-load"}'
curl -s -X DELETE $API/v1/session/$SID -H "x-api-key: $KEY"
curl -s $API/v1/session/create -H "x-api-key: $KEY" \
  -H 'content-type: application/json' -d '{"checkpoint_id": "…"}'
```

## Use it from an MCP client

Point any MCP client that supports HTTP servers at `https://your-server/v1/mcp` with the `x-api-key` header. Tools exposed: `create_session`, `execute_code`, `install_packages`, `submit_job`, `get_job`, `session_status`, `terminate_session`, `create_checkpoint`, `restore_checkpoint`, `list_checkpoints`, `delete_checkpoint`.

There is also a stdio MCP package, [`greed-compute-mcp`](https://github.com/Adityakhalkar/greed-compute-mcp) (`npx greed-compute init`), and a small Python one in `mcp-server/`.

## API reference

| Method | Path | What it does |
|---|---|---|
| GET | `/health` | Liveness, warm pool sizes |
| POST | `/session/create` | New session. Body: `template?`, `packages?`, `ttl_seconds?`, `checkpoint_id?` |
| GET | `/session/{id}/status` | Session info and expiry |
| DELETE | `/session/{id}` | End a session |
| POST | `/session/{id}/execute` | Run code. Body: `code` |
| POST | `/session/{id}/execute/stream` | Same, streamed (SSE) |
| POST | `/session/{id}/execute/async` | Background job. Body: `code`, `webhook_url?` |
| GET | `/session/{id}/jobs` | Jobs for a session |
| GET | `/jobs/{id}` | Job status and result |
| POST | `/session/{id}/install` | `pip install`. Body: `packages` |
| POST | `/session/{id}/files` | Upload a file. Body: `filename`, `content` (base64) |
| GET | `/session/{id}/output/{filename}` | Download a file from the session |
| POST | `/session/{id}/checkpoint` | Save state. Body: `name?` |
| POST | `/session/{id}/restore/{checkpoint_id}` | Load a checkpoint into a session |
| GET | `/checkpoints` | Your checkpoints |
| DELETE | `/checkpoints/{id}` | Delete one |
| POST | `/swarm` | Parallel map. Body: `map_fn`, `data`, `template_code?`, `reduce_fn?`, `webhook_url?` |
| GET | `/swarm/{id}` | Swarm status and results |
| POST / GET | `/workspaces` | Create (`name`) / list shared workspaces |
| GET / DELETE | `/workspaces/{id}` | Inspect / delete |
| POST | `/workspaces/{id}/execute` | Run code in a workspace |
| POST | `/workspaces/{id}/invite` | Add a member key |
| DELETE | `/workspaces/{id}/members/{member_key}` | Remove a member |
| GET | `/usage` | Your plan, limits and usage |
| POST | `/mcp` | MCP over HTTP |
| GET | `/llms.cuntext` | Compact API docs for LLMs ([cuntext](https://github.com/Adityakhalkar/cuntext)) |
| POST / GET | `/admin/keys` | Create / list API keys (admin key) |
| POST | `/admin/keys/{key}/revoke` | Revoke a key (admin key) |
| GET | `/auth/github` | GitHub OAuth login |
| POST | `/billing/checkout`, `/billing/portal`, `/billing/webhook` | Stripe |

## Plan limits

Defined in `src/billing/mod.rs`.

| | Free | Pro | Enterprise |
|---|---|---|---|
| Requests / min | 60 | 300 | 2,000 |
| Executions / day | 100 | 5,000 | unlimited |
| Swarms / day | 5 | 100 | unlimited |
| Concurrent sessions | 3 | 20 | 100 |
| Checkpoint storage | 500 MB | 5 GB | 50 GB |
| Checkpoint retention | 7 days | 30 days | 90 days |

`GREED_MAX_SESSIONS` caps live sessions across all users on one server.

## Self-host

### One command on a fresh Ubuntu VM

Built for Oracle Cloud Always Free (Ampere A1, ARM64); works on any Ubuntu 22.04/24.04 machine. Open ports 80 and 443 first.

```bash
curl -fsSL https://raw.githubusercontent.com/Adityakhalkar/greed-compute/main/deploy/setup.sh \
  | sudo bash -s -- api.example.com
```

The domain is optional. Without one the server gets a free `<ip>.sslip.io` hostname with HTTPS. The script installs Docker, opens the firewall, clones the repo to `/opt/greed-compute`, writes `.env` with a fresh admin key and starts the API behind Caddy. Run it again to update.

### Docker Compose

```bash
cp deploy/env.example .env   # fill in GREED_DOMAIN and GREED_ADMIN_KEY at least
docker compose up -d --build
```

The API container runs `privileged` because nsjail creates namespaces for each worker.

### Create an API key

```bash
curl -s https://api.example.com/v1/admin/keys \
  -H "x-api-key: $GREED_ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"name": "my-agent", "tier": "free"}'
# → {"api_key": "gc_…", "name": "my-agent", "tier": "free"}
```

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GREED_ADMIN_KEY` | none | Key for `/v1/admin/*` |
| `GREED_DOMAIN` | none | Hostname Caddy serves |
| `GREED_PUBLIC_URL` | none | Base URL written into the cuntext docs |
| `GREED_BASE_URL` | none | Base URL for Stripe redirects |
| `GREED_MAX_SESSIONS` | 16 | Live sessions across all users |
| `GREED_SESSION_CPU_SECONDS` | 600 | Total CPU seconds per session |
| `GREED_DB_PATH` | `greed-compute.db` | SQLite database (keys, usage, checkpoints) |
| `GREED_CHECKPOINT_DIR` | `/tmp/greed-compute/checkpoints` | Where checkpoint files are stored |
| `GREED_PYTHON` | `.venv/bin/python3`, else `python3` | Python used for workers |
| `GREED_ALLOW_UNSANDBOXED` | off | Dev only: run without nsjail |
| `FRONTEND_URL`, `GREED_UPGRADE_URL` | | Dashboard login redirect and upgrade link |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | | GitHub OAuth (callback `/v1/auth/github/callback`) |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_PRO`, `STRIPE_PRICE_ENTERPRISE` | | Paid plans, optional |

## Local development

```bash
./scripts/setup-python-env.sh          # .venv with numpy, pandas, scikit-learn, matplotlib, scipy
pip install dill                       # into .venv, for checkpoints
GREED_ALLOW_UNSANDBOXED=1 GREED_ADMIN_KEY=dev cargo run
# listens on 0.0.0.0:8080
```

Tests:

```bash
cargo test
python3 bench/e2e_server.py http://127.0.0.1:8080 dev   # full suite; jail probes need nsjail (Linux)
```

## Layout

```
src/
  main.rs          startup, sandbox self-test, TTL sweeper, retention cleanup
  api/             routes, auth + rate limits, MCP, swarm, workspaces, billing
  sandbox/         session manager, templates, warm pools
  runtime/         Python worker process, nsjail launch
  billing/         plan limits
  db/              SQLite
sandbox/worker.py  the Python side: exec, plots, summaries, checkpoints
bench/             end-to-end tests, jail escape probes, output-token benchmark
deploy/            setup.sh, Caddyfile, env.example
docs/cuntext/      LLM-facing API docs served at /v1/llms.cuntext
```

## Known limits

- The 2 GB address-space limit is not a true RAM cap. cgroup memory limits are next.
- Per-plan `max_execution_secs` is not enforced yet; every execution gets 30 s.
- Packages installed with `/install` are re-installed for each new session.

## License

MIT. See [LICENSE](LICENSE).
