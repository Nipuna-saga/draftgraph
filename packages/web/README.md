# draftgraph — Web App

The `arti-web` package: a FastAPI backend, a procrastinate queue worker, and a React
SPA (`frontend/`) on top of the pipeline library in [`packages/core`](../core). The
pipeline itself — agents, task scheduler, job registry, migrations — lives there; this
package only adds the web layer: invite-only accounts, starting/resuming/stopping jobs,
answering human gates in the browser, live progress over WebSocket, budgets, model
settings, and publishing finished articles to the site.

## Setup

From the repo root (one venv for the whole workspace):

```bash
uv sync --all-packages

# Backend — SQLite by default; set AGENTIC_DB_URL for Postgres (needed for the worker)
.venv/bin/uvicorn backend.api.app:app --reload      # → http://127.0.0.1:8000

# Frontend (separate terminal)
cd packages/web/frontend && npm install && npm run dev   # → http://localhost:5173
```

Open http://localhost:5173. The Vite dev server proxies `/api` to the backend, so
there's a single origin in development and CORS never comes into play.

API docs are at http://127.0.0.1:8000/docs.

The full stack in Docker (Postgres, API, worker, frontend, with live reload) is
`deploy/docker-compose.yml` — run `docker compose up --build` from `deploy/`.
It uses insecure development defaults: for a public deployment, set your own
`AGENTIC_SESSION_SECRET` and database password, and serve it over HTTPS.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `AGENTIC_REPO` | parent directory | pipeline checkout root, used to locate the two below |
| `AGENTIC_DB` | `$AGENTIC_REPO/data/jobs.db` | SQLite job registry |
| `AGENTIC_CONFIG` | `$AGENTIC_REPO/config/default.yaml` | pipeline config |
| `AGENTIC_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | allowed browser origins |
| `AGENTIC_PUBLISH_REPO` | unset | site repo as `owner/name`; publishing is disabled unless this and the token are set |
| `AGENTIC_PUBLISH_GITHUB_TOKEN` | unset | fine-grained PAT on that repo only — Contents + Pull requests: read/write, Deployments: read |
| `AGENTIC_PUBLISH_BASE_BRANCH` | `main` | branch Vercel deploys production from; PRs target it |
| `AGENTIC_PUBLISH_SITE_URL` | unset | live site origin, for an article's live link (`<site>/<slug>`) |
| `PUBLIC_ORIGIN` | unset | this app's own origin, for linking a publish PR or Slack message back to its job |
| `AGENTIC_SLACK_BOT_TOKEN` | unset | the Slack bot's token (`xoxb-…`); notifications are off unless this and the channel are set |
| `AGENTIC_SLACK_CHANNEL` | unset | channel to post in — a `#name` or a channel id |
| `AGENTIC_SLACK_SIGNING_SECRET` | unset | the Slack app's signing secret; `/write` is off (404) unless set |

## API

| Path | Returns |
|---|---|
| `GET /health` | liveness |
| `GET /api/jobs` | job list — `status`, `tag`, `search`, `limit`, `offset` |
| `GET /api/jobs/{id}` | job detail (full or partial id) |
| `GET /api/jobs/{id}/stages` | execution audit trail from the `stages` table |
| `GET /api/jobs/{id}/tasks` | scheduler task-graph snapshot from `state.json` |
| `GET /api/jobs/{id}/cost` | token usage and spend from `usage.json` |
| `GET /api/jobs/{id}/publication` | latest publication (PR, preview URL, live URL), refreshed from GitHub; `null` if never published |
| `POST /api/jobs/{id}/publication` | admin: open a PR on the site repo with the article; Vercel builds the preview |
| `POST /api/jobs/{id}/publication/merge` | admin: merge that PR — puts the article live |
| `GET /api/styles` | suggested writing styles for new jobs (any other style works too) |
| `POST /api/slack/commands`, `POST /api/slack/interactions` | Slack's `/write`, its form, and button clicks — see [Slack](#slack) |

### Publishing

A completed article goes to the site (a Next.js + MDX repo that Vercel deploys from
git) in two human steps, both via the GitHub API — the server never clones the site:

1. **Open preview** renders the job with the pipeline's `SupplyChainPublisher.render()`,
   commits the MDX and images to `publish/<slug>` in one commit, and opens a PR. Rule
   failures (e.g. a slug that already exists on the site) block it with a 422.
2. Vercel builds a preview deployment for the branch; the job page polls until GitHub's
   deployments API reports it, then links straight to the article on it.
3. **Publish to site** merges the PR, and Vercel deploys production. Nothing merges
   without that click. A PR merged or closed directly on github.com is picked up the
   next time the publication is read.

**Update preview** (the same `POST .../publication` on an open PR) re-renders the
article and, if it changed — a publisher fix, a new date — pushes it to the PR's branch;
the PR and its preview follow, and the old preview link is dropped until the new build
is up. An unchanged render pushes nothing.

### Slack

Each job gets a thread in one channel (`backend/slack.py`). When a pipeline session
ends, the job's thread gets a message — waiting at a gate (and which one), finished,
failed (with the error), or paused (with the reason, e.g. the budget) — linking to
`/jobs/<id>`. The first message starts the thread; later ones reply to it and are also
shown in the channel. A message Slack refuses is logged and dropped; it never affects
the job.

**Starting a job:** `/write` (or `/write <topic>`) opens a form: topic, words, a style
from the same suggestions as the web form (`STYLE_PRESETS`, also served at
`GET /api/styles`), or a custom style. Submitting it arrives at `/api/slack/interactions`,
and any problem (a short topic, an out-of-range length, no budget left) is shown next to
its field in the form. To skip the form, give options inline:
`/write <topic> | words=1500 | style=<style>`. `POST /api/slack/commands` checks Slack's signature on the raw body
(and refuses requests older than five minutes), looks up the sender's email with
`users.info`, and runs the job as the Writer account with that email — anyone without
one is refused. The job goes through the same `start_job` as `POST /api/jobs` (budget,
busy checks), and its thread starts with "started by @you". Replies are ephemeral.

**Buttons:** a gate's message carries its answers — *Approve queries*; *Choose* per
angle or *Suggest other angles*; *Approve*, *Skip* or *Regenerate* images — and a
finished job's carries *Open preview*, which opens the PR and posts *Show preview* and
*Publish* (with a confirmation). Clicks arrive at `POST /api/slack/interactions`
(signed like `/write`), are acknowledged at once, and are handled in a background task
that reports back through the click's `response_url`: on success the clicked message is
replaced with who did what (buttons gone); a refusal goes to the clicker alone. Gate
answers go through `submit_answer`, the same as `POST /jobs/{id}/gate`, and a button for
a gate that's no longer pending is refused. The clicker must be able to open the job in
the web app; opening a preview and publishing are admin-only. Editing queries or giving
an angle hint stays on the job's page.

Setup, once:

1. **Create the app**: api.slack.com/apps → *Create New App* → *From a manifest* →
   your workspace → paste [`deploy/slack/manifest.yml`](../../deploy/slack/manifest.yml), with
   `writer.example.com` changed to your own host.
2. **Install it**: *Install App* → *Install to Workspace*, then copy the *Bot User
   OAuth Token* (`xoxb-…`).
3. **Invite the bot** to the channel: `/invite @writer` in it.
4. **Configure**: `AGENTIC_SLACK_BOT_TOKEN`, `AGENTIC_SLACK_CHANNEL` and
   `AGENTIC_SLACK_SIGNING_SECRET` (*Basic Information* → *App Credentials*).

When the manifest changes (new scopes or commands), paste it again under *App Manifest*
and reinstall the app when Slack asks; the bot token stays the same.

## Layout

```
backend/
  api/
    app.py           # application factory + lifespan
    config.py        # env-driven settings (repo root, DB, budget, publishing, …)
    deps.py          # registry, current-user, and job-lookup dependencies
    schemas.py       # response models (the API contract)
    routers/         # jobs, gates, auth, admin, meta, publish, ws
  gates.py           # DatabaseGates — the web app's human gates, injected into the core
  orchestrator_factory.py  # builds an Orchestrator wired for web mode
  runner.py          # starts/resumes runs (queue on Postgres, in-process on SQLite)
  worker.py          # procrastinate worker: runs pipeline sessions
  publish.py         # article → site-repo pull request → merge
frontend/src/        # typed API client, hooks, components; App.tsx maps views to URLs
                     # (/jobs/<id>, /new, /admin, …) so a job can be linked to directly
tests/               # httpx ASGI transport against the real app
```

## Development notes

- **The core is a workspace dependency** (`arti-core = { workspace = true }` in
  `pyproject.toml`), installed editable, so core changes are picked up without a
  reinstall — and a change touching both lands in one commit.
- **The core never imports this package.** Anything the pipeline needs from the web
  layer — human gates, checkpoint hooks — is injected (see `orchestrator_factory.py`).
  import-linter enforces it.
- **Response models are separate from the pipeline's internal models** on purpose, so
  `project_path` (a server filesystem path) and `config_snapshot` never reach the wire,
  and internal refactors can't silently change the API contract.
- **`/cost` reads `usage.json`**, which has real per-call figures with an exact
  input/output split.
- **`/tasks` returns `[]` for older jobs** that predate task-graph checkpointing; the UI
  falls back to showing stages.

## Quality gates

Shared with the rest of the repo — `.venv/bin/pre-commit run --all-files` from the root
runs ruff, bandit, mypy, import-linter, and this package's tests with a 98% coverage
floor on `backend/`. The frontend is checked separately:

```bash
cd packages/web/frontend && npm run build    # tsc + vite build
```

## Roadmap

See [`docs/productionization_plan.md`](../../docs/productionization_plan.md).
