# Productionization Plan — Multi-User Web App

Status: **mostly implemented** — see §9 for per-phase status. Target: a hosted multi-user web application
(FastAPI backend + SPA frontend), where several people can each run article jobs
concurrently against the pipeline described in [architecture.md](architecture.md).

**Decisions settled (2026-08-11):**

- **Platform keys for v1** — the operator's own provider keys, shared by all users.
  BYO-keys deferred (§6). Consequence: **quotas are mandatory before anyone else gets
  access**, because every token is on the operator's bill.
- **The CLI stays exactly as it is.** Web-only code lives in a new top-level `web/`
  package; both it and the CLI import the same shared pipeline from `src/`. See §2.

---

## 1. What actually changes vs. single-user

The pipeline core — `Orchestrator`, `Scheduler`, `HandlerContext`, the agents, the
`WritingStrategy` implementations — **does not change**. That's the payoff of the
task-graph refactor. What changes is everything around it:

| Layer | Today (CLI, single user) | Multi-user web app | Why it must change |
|---|---|---|---|
| Human gates | blocking `Prompt.ask()` in-process | **durable DB-backed gates** (§4) | the answer arrives in a different process from the one that ran the job |
| Job execution | runs in the CLI process | separate **worker tier** | web workers must stay short-lived; a job runs for many minutes |
| Database | SQLite via `aiosqlite` | **Postgres** | multiple processes writing concurrently; SQLite serialises writers and locks |
| Job output | local dir `projects/<ts>_<slug>/` | **object storage** (S3/R2) | workers and web tier are different machines; local disk isn't shared |
| Config | global `config/default.yaml` | per-user rows in DB, YAML as default | users want different models/strategies |
| Identity | none | **user accounts + per-user data scoping** | obvious |
| LLM keys | one `.env` for the operator | platform-owned + quotas for v1, per-user later | §6 |
| Cost | `usage.json` per job, informational | per-user rollup + enforced budget | someone has to pay |

The rest of this document is about those rows, in rough order of difficulty.

---

## 2. Repo layout — how the CLI and web app coexist

> **As built (2026-10-18):** one repo, a uv workspace with three packages —
> `packages/core` (`arti_core`, the former `src/`, plus the migrations), `packages/cli`
> (`arti_cli`: the Click entry point and terminal gates), and `packages/web` (`backend`:
> API, procrastinate worker, SPA). The web app spent a while as a separate repo
> consumed as a path dependency; that cost two deploy keys, a
> push per repo per feature, and unpinned version skew, so it was merged back in with
> its history. The core-never-imports-an-app rule below is enforced by import-linter
> rather than by convention, and the gates are now always injected — the core has no
> UI fallback of its own. The sketch below is the original proposal, kept for its
> rationale.

```
draftgraph/
├── src/                     # SHARED pipeline core — imported by both entry points
│   ├── agents/  tasks/  models/  writing/  voting/  search/  jobs/  utils/
│   ├── cli/                 # CLI-mode human gates (blocking prompts) — unchanged
│   ├── main.py              # CLI entry point (Click) — unchanged
│   └── supply_chain.py
├── web/                     # NEW — nothing here is imported by the CLI
│   ├── api/                 # FastAPI app: routers, schemas, deps
│   ├── worker/              # ARQ worker entry point
│   ├── gates.py             # API-mode gates (parking, §4)
│   ├── db/                  # SQLAlchemy models + Alembic migrations
│   └── frontend/            # Vite + React SPA
├── tests/                   # covers src/ and web/
└── pyproject.toml           # web deps live behind an optional `[web]` extra
```

**Why shared-core rather than a forked copy:** duplicating `src/` would mean every
pipeline fix, prompt tweak, and provider update has to be done twice, and the two copies
would diverge within weeks. The task-graph refactor was specifically what made the
pipeline reusable by a second caller — forking it now would throw that away.

**How the CLI stays unaffected while `src/` evolves:**

- **Dependencies stay separate.** FastAPI, ARQ, SQLAlchemy, and asyncpg go in a
  `[project.optional-dependencies] web` extra. `uv sync` (CLI dev) doesn't install the
  server stack; `uv sync --extra web` does.
- **The database change is dialect-agnostic, not a swap.** Migrating `JobRegistry` to
  SQLAlchemy 2.0 async means one implementation serving two connection URLs:
  `sqlite+aiosqlite:///data/jobs.db` for the CLI, `postgresql+asyncpg://…` for the web
  app. The CLI keeps its zero-setup local SQLite file. (This also rules out
  Postgres-only `JSONB` — use SQLAlchemy's portable `JSON` type, which still maps to
  `JSONB` on Postgres.)
- **Gates were already an injection point.** `HandlerContext.query_gate` /
  `angle_gate` / `image_gate` are injected callables. The CLI keeps passing its
  blocking `arti_cli/*.py` implementations; the web app passes the parking ones from
  `web/gates.py`. Neither knows about the other.
- **The one shared-core change the CLI does feel** is the `IMAGES` task split (§4).
  Handled so both modes work identically: the gate returning `None` means "regenerate",
  and the `IMAGE_GATE` handler emits a fresh `PLAN_IMAGES` + `IMAGE_GATE` pair — the
  same emission pattern the review→revision loop already uses. The CLI's interactive
  regenerate loop keeps working, it just lives in the graph instead of a `while True`.
- **The test suite is the guarantee.** 348 tests currently cover the CLI paths; they
  must stay green through every phase. That's the actual enforcement of "CLI unchanged",
  not discipline.

---

## 3. Deployment topology

```
                        ┌──────────────────┐
   browser ────────────▶│  SPA (static)    │
                        │  Vite + React    │
                        └────────┬─────────┘
                                 │ HTTPS (JSON + SSE)
                        ┌────────▼─────────┐
                        │  FastAPI (N pods)│  stateless — no job state in memory
                        │  auth, CRUD,     │
                        │  gate submission │
                        └───┬──────────┬───┘
                            │          │
              enqueue/read  │          │  read/write
                            ▼          ▼
                 ┌──────────────┐  ┌──────────────────┐
                 │ Redis        │  │ Postgres         │
                 │ (queue +     │  │ users, jobs,     │
                 │  pub/sub)    │  │ stages, gates,   │
                 └──────┬───────┘  │ usage, configs   │
                        │          └────────┬─────────┘
                  consume│                  │
                 ┌──────▼───────────────────▼─────────┐
                 │  Worker tier (M pods)              │
                 │  Orchestrator + Scheduler + agents │  ← unchanged code
                 └──────────────┬─────────────────────┘
                                │ artifacts
                       ┌────────▼─────────┐
                       │ S3 / R2 bucket   │
                       │ per-job folders  │
                       └──────────────────┘
```

The critical property: **the web tier holds no job state in memory.** Any FastAPI pod
can serve any request for any job, because all job state lives in Postgres and all
artifacts live in object storage. That's what makes it horizontally scalable and
deploy-safe.

**As deployed (2026-10):** one VPS running Docker Compose — Postgres doubles as the
queue (procrastinate) and pub/sub (LISTEN/NOTIFY), so there's no Redis, and artifacts
stay on a local volume (Phase 2b deferred). Caddy serves the SPA and terminates TLS.
The scripts for that deployment aren't part of this repo; `deploy/docker-compose.yml` is
the local stack.

---

## 4. Durable human gates (the core redesign)

This is the part that genuinely can't be carried over from the single-user plan.

### Why the in-process approach breaks

The single-user design suspended each gate on an `asyncio.Event` and had the POST
handler call `event.set()`. That requires the waiting coroutine and the answering
request to be **in the same process**. With N web pods and M worker pods, the POST
lands wherever the load balancer sends it — almost never the pod running the job. And
even if you pinned them, holding a coroutine for hours means every deploy kills every
parked job.

### The approach: gates park the job, they don't block it

Instead of waiting, a gate handler **saves state, records what it needs, and stops the
graph.** When the human answers, the API writes the answer into the job's state and
enqueues a fresh resume — the pipeline rebuilds its task graph and continues past the
gate.

This works because the guard-flag seed graph (`arti_core/tasks/graph.py`) already makes
`resume` a first-class operation. Parking at a gate is just a resume boundary.

**New `gates` table:**

```sql
gates(
  id, job_id → jobs, kind,          -- 'query' | 'angle' | 'image'
  payload JSONB,                     -- what the UI renders (queries / angles / prompts)
  status,                            -- 'pending' | 'resolved' | 'cancelled'
  answer JSONB,                      -- what the human submitted
  created_at, resolved_at
)
```

**New scheduler concept — parking.** Currently a handler either returns (optionally
emitting tasks) or raises. Add a third outcome:

```python
# arti_core/tasks/scheduler.py
class TaskParked(Exception):
    """Raised by a handler that cannot proceed until external input arrives.
    The scheduler stops the graph cleanly — this is NOT a failure."""

# in Scheduler._on_failure, before the critical-failure path:
if isinstance(exc, TaskParked):
    task.status = TaskStatus.PENDING     # not FAILED — it must re-run on resume
    self._parked = True                  # tells run() to stop dispatching
    return
```

`Scheduler.run()` then returns normally when `self._parked` is set, skipping the
deadlock check, and `Orchestrator` marks the job `AWAITING_INPUT` instead of
`COMPLETED`.

**Gate handlers in API mode** (`arti_core/api/gates.py`, alongside the existing
`arti_cli/*.py`):

```python
async def api_angle_gate(state: PipelineState, ctx) -> PipelineState:
    gate = await ctx.gate_store.find_resolved(state.job_id, kind="angle")
    if gate is None:
        await ctx.gate_store.create(
            job_id=state.job_id, kind="angle",
            payload={"angles": [a.model_dump() for a in state.proposed_angles]},
        )
        raise TaskParked                       # job parks here; worker slot freed
    state.chosen_angle_id = gate.answer["angle_id"]
    return state
```

The same three callables are still injected via `HandlerContext.query_gate` /
`angle_gate` / `image_gate` — **`arti_core/tasks/handlers.py` needs no changes for gates.**
That injection seam, built during the scheduler refactor, is what makes this a
localised change instead of a rewrite.

### The guard-granularity problem (and why it's cheap to fix)

For parking to avoid wasting LLM calls, the seed graph must be able to pre-complete
work that happened *before* the gate but not after it. Two of the three gates need
attention:

**Query gate — already correct.** `queries_approved` guards exactly
`plan_queries` + `query_gate`. Setting it on resume skips both, and `search` runs next.
No change needed.

**Angle gate — needs a 3-line fix, no new state fields.** Today all three planning
tasks share one guard (`graph.py:87,93,99`):

```python
done_plan = state.plan is not None   # covers propose_angles, angle_gate, build_plan
```

So resuming after an angle pick would re-run `propose_angles` — a wasted Anthropic
call, and worse, it would overwrite `proposed_angles` so the chosen id may no longer
match. The fix uses fields that **already exist** on `PipelineState`:

```python
done_propose   = bool(state.proposed_angles) or done_plan
done_angle_gate = state.chosen_angle_id is not None or done_plan
done_build_plan = done_plan
```

**Image gate — needs the `IMAGES` task split.** `handle_images` currently does
plan → gate → generate in one handler with an internal `while True` regenerate loop.
For durable parking that becomes three tasks:

| New TaskType | Guard | Notes |
|---|---|---|
| `PLAN_IMAGES` | `bool(state.image_prompts)` | writes `images/prompts.json` |
| `IMAGE_GATE` | `state.image_prompts_approved` | parks; "regenerate" answer clears `image_prompts` so `PLAN_IMAGES` re-runs |
| `GENERATE_IMAGES` | `bool(state.generated_images)` | the Imagen loop + `article_with_images.md` |

This is the largest single code change in the plan, but it's mechanical — the handler
body splits along lines already marked by its own `Step A / B / C / D` comments.

### Why not a durable-execution engine

Temporal/Restate would give this for free. Deliberately not proposed: they're a heavy
operational dependency, and the existing guard-flag resume already provides ~80% of
what's needed. Worth revisiting only if parking logic starts sprawling.

---

## 5. Data layer

### Postgres migration

`JobRegistry` is raw `aiosqlite` with `?` placeholders and a hand-rolled `_SCHEMA`
DDL string. Multi-user means the schema will evolve, so this is the moment to adopt
**SQLAlchemy 2.0 (async) + Alembic**, not just swap the driver:

- Placeholders (`?` → `$1`/named), `INTEGER PRIMARY KEY` → `BIGSERIAL`/`uuid`,
  `TEXT` JSON columns → real `JSONB` (the registry currently `json.dumps`es
  `preferences`, `config_snapshot`, `tags`, `metadata` into TEXT — `JSONB` makes those
  queryable, which the dashboard will want).
- `# nosec B608` in `list_jobs` goes away — the dynamic `WHERE` becomes a SQLAlchemy
  expression instead of an f-string.
- The 130 registry/stage-tracker tests are the safety net for this refactor; they
  currently run against real SQLite in `tmp_path`, so they'd move to a Postgres
  test container (`pytest-postgresql` or testcontainers).

New/changed tables: `users`, `gates` (§4), `api_credentials`, `user_configs`,
`usage_ledger`; `jobs` gains `user_id`.

### Object storage

Every `Path(state.project_path) / ...` write becomes an artifact-store call. Introduce
a narrow interface so local-disk stays the test/dev implementation:

```python
class ArtifactStore(Protocol):
    async def write(self, job_id: str, rel_path: str, data: bytes | str) -> None: ...
    async def read(self, job_id: str, rel_path: str) -> bytes: ...
    async def list(self, job_id: str, prefix: str) -> list[str]: ...
    async def signed_url(self, job_id: str, rel_path: str, ttl: int) -> str: ...
```

`signed_url` is what lets the image-approval UI show generated PNGs without proxying
them through FastAPI. `state.json` moves to Postgres (a `JSONB` column on `jobs`) —
it's small, it's read on every resume, and having it in the DB removes a
read-modify-write race between the web tier and workers.

**The publish flow changes shape.** `SupplyChainPublisher --output-dir` writes into a
local site checkout. Hosted, that becomes either "download the MDX bundle" or "open a
PR against the user's connected repo" (GitHub App). The latter is much nicer and is the
natural v2 of the publish screen.

---

## 6. API keys, quotas, and cost attribution

**Decision: platform keys for v1** — the operator's own provider keys in server env
vars, shared by every user. BYO-keys deferred.

### What this simplifies

`ModelRouter` can stay exactly as it is. It reads `os.getenv` in `_create_provider()`,
which is precisely right when there's one set of keys for the whole deployment — no
constructor change, no credential threading, no `credentials` table, no envelope
encryption. That's a meaningful chunk of work deferred.

### What this makes mandatory

Every token is on the operator's bill, so **quota enforcement is a prerequisite for
letting anyone else in**, not a later polish phase. Two layers:

1. **Pre-flight**: `POST /jobs` rejects if the user is over their monthly budget.
   Cheap, and stops the common case.
2. **Mid-flight**: a `max_cost_usd` entry in the scheduler's existing `Budgets`, checked
   against `router.get_usage()` before dispatching each task. This is a natural
   extension of the budget machinery already in `Scheduler._emit` rather than new
   infrastructure, and it's what stops a single pathological job (e.g. a revision loop
   burning Opus calls) from running away.

Combined with invite-only access, that's enough control to be safe without building
billing.

### Keeping the BYO door open cheaply

One small seam now avoids a refactor later — resolve credentials through an indirection
rather than reading env vars at the call site:

```python
class CredentialProvider(Protocol):
    def api_key(self, provider_name: str) -> str | None: ...

class EnvCredentials:           # v1 — reads ANTHROPIC_API_KEY etc. from env
    def api_key(self, provider_name: str) -> str | None: ...

class UserCredentials:          # later — decrypts the user's stored keys
    def __init__(self, user_id: str, vault: Vault): ...
```

`ModelRouter` takes an optional `credentials: CredentialProvider | None = None`,
defaulting to `EnvCredentials()` so **the CLI's behavior and call signature are
unchanged**. Adding BYO later becomes "implement `UserCredentials` and pass it in"
rather than rewriting the router. Worth doing at the point the router is next touched —
not urgent enough to justify its own change now.

### Cost attribution

Per-job cost tracking already exists via `usage.json`, read by `backend/costs.py`
and summed across jobs by `backend/budget.py` for the single-tenant budget ceiling
(§4/§8 — `AGENTIC_BUDGET_USD`, enforced pre-flight and mid-run via the checkpoint
hook). `stages.model_used`/`tokens_used` were the original plan for this but were
never populated and are now removed — usage.json's per-call input/output split is
strictly better data. Multi-user needs a `usage_ledger` rollup keyed by `user_id` +
month, written when a job completes, so both the per-user quota check and dashboard
read one cheap row instead of re-aggregating every job's usage.json per request.

---

## 7. API surface (v1)

Unchanged from the single-user plan except: everything is scoped to the authenticated
user, and gate endpoints write to the `gates` table instead of an in-memory event.

| Method & path | Notes |
|---|---|
| `POST /auth/login`, `/auth/logout`, `GET /auth/me` | session cookie or JWT |
| `GET /jobs` | **scoped to `user_id`** — filters: status, tag, limit |
| `POST /jobs` | **quota check first** (§6), then create job row + enqueue to Redis |
| `GET /jobs/{id}` | job + `state.json` + `tasks` snapshot for the task tree |
| `GET /jobs/{id}/stages` | existing audit trail |
| `GET /jobs/{id}/gate` | current pending gate + payload, or 204 |
| `POST /jobs/{id}/gate` | submit answer → resolve gate row → enqueue resume |
| `POST /jobs/{id}/resume` | manual resume for failed/paused jobs |
| `POST /jobs/{id}/cancel` | cooperative cancel flag the scheduler checks between tasks |
| `GET /jobs/{id}/artifacts/{path}` | 302 to a signed URL |
| `POST /jobs/{id}/publish` | MDX bundle download, or PR-to-repo in v2 |
| `GET /jobs/{id}/events` | SSE progress stream (Redis pub/sub fan-out) |
| `GET /usage` | per-user cost rollup |

**Authorization**: a single `get_current_user` dependency plus a `load_owned_job(id)`
dependency that 404s (not 403) on another user's job. Every job route depends on the
latter — that's the one invariant to test exhaustively, since it's the whole tenancy
boundary.

**Progress streaming**: workers publish log lines to a Redis channel per job; the SSE
endpoint subscribes. This replaces the single-user in-memory `asyncio.Queue` and is the
reason Redis is in the stack even if the queue itself were Postgres-based.

---

## 8. Queue and worker tier

✅ **Done (2026-08-16), via `procrastinate`.** `backend/queue_app.py` (the App and
`run_pipeline_job` task), `backend/worker.py` (`python -m backend.worker`, the standalone
process), `backend/pg_broadcast.py` (LISTEN/NOTIFY for WS push across the API/worker
process boundary — a separate concern from procrastinate's own internal use of
LISTEN/NOTIFY to wake idle workers). `backend/runner.py` routes to the queue when
`is_postgres(settings)`, and keeps the interim in-process path otherwise — SQLite has no
procrastinate connector, so local dev and most of the test suite still use that path
unchanged. Verified against a real throwaway Postgres server: enqueue → worker claims via
`SELECT … FOR UPDATE SKIP LOCKED` → runs → checkpoint hook snapshots live cost and NOTIFYs
→ a real LISTEN subscriber receives it.

Two things resolved differently than originally sketched below, worth recording:

- **Live progress crosses the process boundary via the database, not memory.** The API
  process serving `/api/stats`/`/api/budget`/the WS endpoint has no in-memory Orchestrator
  to ask once a job runs in a separate worker process — `jobs.live_cost_usd` /
  `live_input_tokens` / `live_output_tokens` (nullable, set on every checkpoint, cleared
  when the run stops) answer "what's running and how much has it spent" instead. With
  several worker processes (production runs three), that's several rows at once: totals
  and each worker's own budget check sum every live job, not just one.
- **Cancellation reuses `asyncio.CancelledError`, not a hand-rolled flag.** Both the
  budget guard and procrastinate's own cooperative abort (`context.should_abort()`, backed
  by a real `abort_requested` column procrastinate already ships) raise
  `asyncio.CancelledError` from the checkpoint hook — the same signal `Orchestrator.run()`
  already treats as a resumable pause. `backend/worker.py` then translates that into
  `procrastinate.exceptions.JobAborted` before it can escape to procrastinate's dispatch
  loop, which would otherwise treat a bare `CancelledError` as real task cancellation
  rather than "this job stopped early, resume later."

The original recommendation (kept below for the reasoning that led here — still accurate):

**Revised recommendation (2026-08-13): a Postgres-backed queue, no Redis.** The earlier
recommendation here was ARQ; that still works, but it buys a second service for no
benefit this project can currently use.

Postgres has been a work queue since 9.5, via `SELECT … FOR UPDATE SKIP LOCKED`:
`FOR UPDATE` locks the row a worker picks, and `SKIP LOCKED` makes a second worker skip
already-locked rows rather than block behind them. `LISTEN`/`NOTIFY` (supported natively
by asyncpg) gives low-latency wakeup, so polling isn't required either.

Two reasons this is the better fit here:

- **Zero new services**, which is the whole point of the cheap single-box hosting target
  (§3). Redis's throughput advantage is irrelevant at tens of articles per *day*.
- **Enqueue becomes transactional**, which is a correctness win rather than an ops
  saving. `POST /jobs` can insert the `jobs` row and the queue row in one commit. With
  Redis there are two systems and the classic dual-write failure: the job row commits,
  the enqueue fails, and a job exists that never runs. The same applies directly to
  durable gates (§4) — resolving a gate row and re-enqueueing the job become one atomic
  commit instead of a window where the gate is answered but nothing picks the job up.

**Don't hand-roll it.** `procrastinate` is Postgres-backed, asyncio-native, and ships
retries, cron, and LISTEN/NOTIFY — ARQ-like ergonomics with Postgres as the only
dependency. `pgqueuer` is a newer alternative. Verify current maintenance status on
either before committing.

**Why not Celery**, recorded so it isn't relitigated: Celery is the most mature option
and would be the obvious pick for a sync app, but it's the wrong shape here. Bridging to
async means `asyncio.run()` inside a sync task, and (a) an async SQLAlchemy pool is bound
to the loop that created it, so per-task loops force a fresh engine and discard pooling —
the exact capability Postgres was adopted for; (b) Celery enforces timeouts by killing
the process, bypassing `Scheduler.run`'s `finally` block and orphaning already-billed LLM
calls; (c) its process concurrency doesn't coordinate with the scheduler's per-`resource`
semaphores, which are per-process. Workarounds exist (`celery-aio-pool`, a custom
bootstep) — machinery for no gain.

Worker job function stays thin either way — that's the point:

```python
async def run_article_job(ctx, job_id: str) -> None:
    config, creds = await load_user_context(job_id)
    registry = JobRegistry(url=...)          # Postgres
    state = PipelineState.model_validate(await registry.load_state(job_id))
    orch = build_orchestrator(config, registry, creds, mode="api")
    await orch.run(state, job_id)            # parks at a gate, or completes
```

**The trap specific to this workload:** a run takes ~5 minutes, so do *not* hold the
`FOR UPDATE` lock for its duration — a 5-minute transaction blocks vacuum and bloats the
table. Claim in a short transaction (`status='running'`, commit, release), run the job
outside any transaction, update status at the end. That requires a **reaper**: a worker
that dies mid-job leaves a row stuck in `running`, so something must reset rows whose
`locked_at` exceeds a timeout. A library handles both for you.

Cross-job provider rate limiting remains a genuinely new concern — `Task.resource` only
coordinates inside one scheduler instance. A Postgres advisory lock or token-bucket table
covers it without adding Redis.

**Job cancellation** wants a cooperative check: `Scheduler` reads a `cancel_requested`
flag between task dispatches and stops cleanly, rather than hard-killing a worker
mid-LLM-call and orphaning spend.

---

## 9. Phased delivery

Each phase is intended to be independently shippable and testable.

| Phase | Scope | Risk |
|---|---|---|
| **0** | `web/` package scaffold + `[web]` extra + **read-only** FastAPI over the *existing SQLite* registry (list/get/stages/tasks/cost). No auth, no writes, no Postgres. | very low — validates the shared-core boundary with zero pipeline changes |
| **1** | ✅ **Done** — `JobRegistry` → SQLAlchemy 2.0 + Alembic, dual-dialect (SQLite for CLI, Postgres for web), verified against a real Postgres server | low, high-value — everything else depends on it |
| **2a** | ✅ **Done** — `state.json` moved into a `jobs.state` JSON column; DB is authoritative for resume, and the API serves the task graph without filesystem access | low |
| **2b** | `ArtifactStore` abstraction + S3/R2 impl. **Deferrable**: on a single-machine deploy the web tier and worker share a disk, so local `projects/` is sufficient and this phase can be skipped entirely | low |
| **3** | ✅ **Done** — `TaskParked` in the scheduler, `gates` table (+ `consume_gate` so an answer satisfies exactly one round), guard-granularity fix, `IMAGES` split into plan/gate/generate, `DatabaseGates` + `GET/POST /jobs/{id}/gate` in the web repo with an interim in-process resume runner | **highest — done before any other write-path web code** |
| **4** | ✅ **Done (2026-08-19)** — `users` table + `jobs.owner_id`, httpOnly signed-cookie sessions (`backend/auth.py`), admin-only `/api/admin/users` for invite-only account creation, `deps.load_job` 404s (not 403s) on another user's job. Bootstrapped via `python -m backend.scripts.create_admin`. | low |
| **5** | ✅ **Done** — procrastinate-backed queue + `backend/worker.py` (§8), replacing the interim in-process runner on Postgres deployments. Gate resolution and re-enqueue are still two separate steps, not one transaction (`answer_gate`'s own docstring notes this) — worth revisiting if that specific race ever bites. | medium |
| **6** | 🟡 **Partial** — single-tenant budget ceiling done (`AGENTIC_BUDGET_USD`, pre-flight + mid-run enforcement via the checkpoint hook, `/api/budget`, `/api/stats`). Still missing: per-user quotas (a `usage_ledger` keyed by `user_id` + month, §6) — Phase 4's `users` table is now in place, so this is unblocked whenever it's prioritized. | medium — mandatory with platform keys |
| **7** | ✅ **Done** — SPA: job list, new-job form, job detail with task-graph DAG + Gantt timeline, three gate screens, rendered article | medium |
| **8** | ✅ **Done, via WebSocket instead of SSE** — `/ws/jobs/{id}` pushes checkpoint events from an in-process pub/sub (`backend/events.py`); polling is now only the fallback while the socket is down. Moves to Postgres LISTEN/NOTIFY (not Redis, consistent with §8's queue call) if this ever runs multi-instance. | low |
| **9** | 🟡 **Partial** — publish to the site done (2026-10-18): a completed job opens a PR on the site repo via the GitHub API (`backend/publish.py`, `publications` table), Vercel's preview deployment of it is the preview, and an admin's explicit Publish click merges it. Still missing: S3/R2 artifact storage and signed URLs. Slack, step 1 done (2026-10-24): a thread per job in one channel, with a message whenever a session ends — at a gate, finished, failed, or paused (`backend/slack.py`). `/write <topic>` starts a job from Slack (signed requests, the sender matched to a Writer account by email, the same `start_job` as the API). Gate messages carry their answers as buttons, and a finished job's thread offers Open preview → Show preview / Publish (admin-only), all through the same gate and publish calls as the web app — so the whole start → gates → preview → publish loop runs from Slack. | low |
| **10** | Cross-job provider rate limiting; per-user cost dashboard; BYO-keys tier | medium |

Two ordering claims worth defending:

**Phase 3 before Phase 5.** Durable gates change pipeline semantics, and they're far
easier to get right while the only consumers are the test suite and the CLI. Building
the write-path web tier first means debugging parking logic through two extra layers of
HTTP.

**Phase 6 before inviting anyone.** With platform keys, an unquotaed user is an
unbounded bill. Phases 0–5 are safe to run solo; Phase 6 is the gate on widening access.

Phase 0 is deliberately the smallest useful slice — a read-only dashboard over the 69
existing jobs, running against the current SQLite file. It proves out the `web/`
boundary, the `[web]` extra, and response-schema design without touching `src/` at all,
and it's independently useful the day it lands.

---

## 10. What stays the same

Worth stating explicitly, because it's the return on the scheduler refactor:

- `arti_core/tasks/handlers.py` — untouched, except splitting `handle_images` into three.
- `arti_core/tasks/scheduler.py` — one new concept (`TaskParked`), no restructuring.
- `arti_core/agents/*`, `arti_core/writing/*`, `arti_core/voting/*`, `arti_core/models/*` — **fully untouched**
  in v1. Platform keys mean `ModelRouter` keeps reading `os.getenv` exactly as it does
  today; the optional `CredentialProvider` seam (§6) only appears when BYO-keys does.
- `arti_core/supply_chain.py` — untouched for MDX generation; only its *destination* changes.
- The CLI — keeps working throughout. It's the fallback when the web app has a bug, and
  it stays the fastest way to debug the pipeline itself.

---

## 11. Remaining open decisions

Resolved: **platform keys** (§6), **CLI kept as-is with a separate `web/` package**
(§2), **who are the users** (invite-only, admin-created accounts — Phase 4, done), and
**frontend framework** (Vite SPA — Phase 7, done). Still open — neither blocks work
already in flight:

1. **Hosting target?** Fly.io / Railway / Render (managed Postgres + Redis, trivial
   worker processes) vs. AWS (more control, more setup). Architecturally neutral;
   decides how much of Phase 1's dev-env work is throwaway. Blocks Phase 1's Postgres
   provisioning, not its code.
2. ~~**Publish destination**~~ — **resolved (2026-10-18): PRs against the operator's
   own site repo**, with a fine-grained token in server env rather than a GitHub App.
   One site, one operator, so there are no per-user installation tokens to store; a
   GitHub App only becomes worth it if other users want to publish to *their* sites.
