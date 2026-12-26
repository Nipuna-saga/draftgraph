# draftgraph

**A resumable multi-agent AI article writer, with human approval gates.**

A multi-agent orchestration system that produces research-backed, publish-ready articles through a pipeline of specialized AI agents. Multiple LLMs collaborate across research, planning, writing, reviewing, and polishing stages.

> For a deep dive into the design, state model, and extension points see **[docs/architecture.md](docs/architecture.md)**.

## Pipeline

```
Topic
  ↓
Query Planner → HUMAN GATE 1 (review queries) → Tavily Search
  ↓
Research Swarm (3 LLMs analyze same sources)
  ↓
Research Merger
  ↓
Planner → proposes 3 angles → HUMAN GATE 2 (pick angle)
  ↓
Section Writers + SEO Agent (parallel)
  ↓
Supervisor Panel (3 LLMs score each section)
  ↓
Revision Loop (up to 3 rounds)
  ↓
Tone Harmonizer
  ↓
Image Planner → HUMAN GATE 3 (review prompts)
  ↓
Image Generation (Gemini Flash)
  ↓
Final Article + article_with_images.md
  ↓
Publish → MDX with frontmatter + images
```

## Quick Start

```bash
# Install the whole workspace (core, CLI, web app + dev tools) into .venv
uv sync --all-packages

# Set up API keys
cp .env.example .env
# Edit .env with your keys: ANTHROPIC_API_KEY, OPENAI_API_KEY, GOOGLE_API_KEY,
# OPENROUTER_API_KEY, TAVILY_API_KEY (the default config uses all five)

# Validate config and API keys
uv run draftgraph validate

# Write an article
uv run draftgraph run "your topic here" --words 2000 --style storytelling

# With images
uv run draftgraph run "your topic" --main-image --content-images 3 --image-style cinematic

# Publish to MDX
uv run draftgraph publish <job-id>
uv run draftgraph publish <job-id> --output-dir /path/to/blog-site
```

(`draftgraph` is the CLI package's entry point; `.venv/bin/draftgraph` works too.)

## Repository Layout

One repo, three packages in a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/), sharing one lock file and one venv:

| Package | Import name | What it is | Depends on |
|---|---|---|---|
| `packages/core` (`arti-core`) | `arti_core` | The pipeline as a library: agents, task scheduler, job registry, supply chain, and the DB migrations | — |
| `packages/cli` (`arti-cli`) | `arti_cli` | Terminal front end: the Click commands and interactive human gates | core |
| `packages/web` (`arti-web`) | `backend` | FastAPI API, queue worker, and the React SPA (`frontend/`) — see [packages/web/README.md](packages/web/README.md) | core |

The core never imports either app, and the apps never import each other — `import-linter` enforces this in pre-commit (`pyproject.toml → [tool.importlinter]`). The core has no UI of its own: each app injects its human gates into the `Orchestrator` (`GateCallables`) — terminal prompts for the CLI, database-backed gates that park the job for the web app.

Shared, outside the packages: `config/` (pipeline YAML + agent prompts), `deploy/` (Dockerfile, a local Compose stack, the Slack manifest), `.github/workflows/` (CI on every PR and push to `main`), `docs/`.

## CLI Commands

| Command | Description |
|---------|-------------|
| `run <topic>` | Start a new article generation job |
| `resume <job-id>` | Resume a paused or failed job |
| `publish <job-id>` | Convert completed job to publish-ready MDX |
| `jobs` | List recent jobs |
| `status <job-id>` | Show detailed job status |
| `cost <job-id>` | Show estimated cost for a job |
| `tag <job-id> <tags...>` | Add tags to a job |
| `export <job-id>` | Export final article markdown |
| `delete <job-id>` | Delete a job |
| `validate` | Verify API keys and model config |

### Run Options

| Flag | Default | Description |
|------|---------|-------------|
| `--words` | 1200 | Target word count |
| `--style` | informative | Writing style — presets (informative, conversational, technical, storytelling) or any custom style, e.g. `"sherlock holmes book"` |
| `--main-image` | off | Generate a hero image |
| `--content-images N` | 0 | Number of in-article images |
| `--image-style` | photorealistic | Visual style (photorealistic, cartoon, watercolor, cinematic, anime, oil-painting) |

Partial job IDs work everywhere — any unique prefix of a job's short ID matches.

### Resume Options

| Flag | Description |
|------|-------------|
| `--from <stage>` | Force-restart from a specific stage: `harmonize`, `images`, or `export`. Resets the matching state flags in memory so phase guards rerun the work. |
| `--archive` | Move existing output from `--from` (and later stages) into `archive/<timestamp>/` before regenerating. No-op without `--from`. |

Without `--from`, `resume` reads the last `state.json` checkpoint and continues from the first incomplete phase. `Ctrl+C` during any run saves state and moves the job to `paused`.

### Publish Options

| Flag | Description |
|------|-------------|
| `--output-dir` | Site directory root. Writes MDX to `<site>/content/articles/<slug>.mdx` and images to `<site>/public/images/articles/<slug>/`. Default: writes to `<project>/publish/`. When set, existing articles in the site are scanned for duplicate slugs and already-used tags. |

## Architecture

### Agents

| Agent | Provider (default) | Role |
|-------|-------------------|------|
| Query Planner | Anthropic | Plans search queries from topic |
| Researcher x3 | OpenRouter (Qwen), Google, OpenAI | Analyze Tavily search results from different perspectives |
| Research Merger | OpenAI | Synthesizes 3 research reports into one |
| Planner | Anthropic | Proposes angles, builds section-level article plan |
| Section Writer | Google (primary) | Writes individual sections from plan |
| SEO Agent | Anthropic | Generates SEO report (keywords, meta description, title tag) |
| Supervisor x3 | Anthropic, Google, OpenAI | Score sections, flag for revision |
| Draft Judge | Anthropic | Picks best draft in competitive mode |
| Draft Merger | OpenAI | Combines best parts of competing drafts |
| Tone Harmonizer | Google | Unifies voice across all sections |
| Image Planner | Anthropic | Creates detailed image generation prompts + places tags in article |

### Writing Strategies

Configured in `config/default.yaml → writing.strategy`:

- **single** — one writer per section, with optional fallback model on failure. Cheapest.
- **round_robin** — sections are distributed across N writers by index. On failure, retries with the next writer in the cycle.
- **competitive** — every writer drafts every section, then a resolution step picks the output:
  - `resolution: judge` — `draft_judge` ranks the drafts and picks a winner per section (a judge report is saved under `drafts/competitive/`).
  - `resolution: merge` — `draft_merger` combines the best parts of all drafts into one section.

All strategies track which writer produced each section in `state.section_writer_assignments`, so revision rounds route feedback back to the original writer for voice consistency.

### Voting Strategies

Three supervisors score every section 0–10 independently (blind peer review). `pipeline.voting_strategy` controls how their verdicts are aggregated:

- **average** (default) — section passes if mean score ≥ `supervisor_approval_threshold` (default 8.0)
- **unanimous** — every supervisor must emit `"approve"`
- **majority** — more than 50% must approve

If any section fails the vote, only that section is regenerated (with combined feedback from every supervisor that flagged it). Other sections stay untouched but are passed as read-only context so the writer preserves flow. The loop runs up to `pipeline.max_revisions` times.

### Retry & Fallbacks

- **Exponential backoff** — `call_with_retry` retries transient failures 3× with 1s → 2s → 4s backoff (capped at 30s). Fatal errors (auth, invalid key, context length exceeded) are detected by substring match and never retried.
- **Planner fallback** — if the configured planner fails, falls back to `planner_fallback` in the config (e.g. Anthropic 529 → OpenAI).
- **Section writer fallback** — `single` strategy retries failed sections with `section_writer_fallback`; `round_robin` retries with the next writer in the cycle.
- **Empty research detection** — providers that return empty/filtered content are dropped from `state.raw_research` before the merge. If all researchers fail, the run errors out with a clear message.
- **SEO failure is non-fatal** — writing proceeds without an SEO report; publish derives one from the chosen plan.
- **Publish tag derivation** — tries multiple available providers in order, falls back silently to `["general"]` if every attempt fails.

### Search & Caching

Tavily is the search provider. Key behaviors:

- `search_depth: advanced` with `include_raw_content=True` so researchers get page text as well as the key passages. Every source gets a fair share of the ~120K characters each researcher reads.
- Concurrent requests are capped by a semaphore (default 3) to respect rate limits.
- Results are cached on disk at `<project>/research/cache/<hash>.json`. The cache key is an order-insensitive SHA256 of the normalized query list — re-running with the same queries is a hard cache hit and skips Tavily entirely.
- Cache is per-project, so resumes stay fast but different jobs don't bleed into each other.

### Checkpointing & Resume

The pipeline runs as a dependency-aware task graph (`arti_core/tasks/`), not a hardcoded sequence — see [docs/architecture.md](docs/architecture.md) for the full design. After every task completes, the orchestrator calls `state.save_to(project_path)`, which writes `state.json`. Each phase still has a guard field on `PipelineState` (e.g. `merged_research`, `assembled_draft`, `final_article`, `image_prompts_approved`) — if the field is populated, the corresponding task is seeded as already complete on the next run. This makes `resume` idempotent: rebuild the task graph, and only incomplete work actually executes.

The `stages` table in the job registry provides a detailed audit trail of what ran, how long it took, how many tokens it cost, and whether a fallback was used.

### Supply Chain (Publish)

The `publish` command transforms a completed job folder into a deploy-ready MDX file. It is a deterministic transformer — no prompts, no `Agent` base class — with exactly one optional LLM call (tag mapping):

- Reads `chosen_plan.json`, `seo_report.json`, `state.json`, and the article body (`final/article_with_images.md` if present, else `final/article.md`).
- Normalizes SEO report shape — handles both nested `seo_analysis.keywords` and flat `suggested_title_tag` / `suggested_meta_description` variants.
- Generates a URL slug from the SEO title, truncated to 60 chars on a word boundary.
- Assembles frontmatter: title, subtitle, date, tags, keywords, excerpt, `seoTitle`, `seoDescription`, `readingTime`, `ogImage`, style.
- Uses an LLM (trying `research_merger` → `seo_agent` → `planner` → `section_writer_2`) to map SEO keywords onto 2–5 tags from a fixed 31-tag vocabulary (including `general` as the fallback). Tags outside the vocabulary are filtered out — the LLM can never invent new ones. If every provider fails, falls back silently to `["general"]`.
- Rewrites `../images/X.png` paths to the target site structure.
- Downgrades every `#` / `##` heading in the body to `###` (h1 is reserved for the page title).
- Copies everything in `<project>/images/` to the destination (excluding `prompts.json`).
- Validates required fields, warns on short/long articles, duplicate slugs, or new tags not yet used in the target site.

The transform itself is `SupplyChainPublisher.render()`, which returns the MDX and image list in memory (`RenderedArticle`) without writing anything; `publish()` wraps it with the local-disk write the CLI uses. The web app calls `render()` directly and commits the result to the site's GitHub repo as a pull request instead, recording each attempt in the `publications` table (PR, Vercel preview URL, live URL).

The tag vocabulary lives in `arti_core/supply_chain.py → TAG_VOCABULARY`. Editing that list is the only supported way to expand tag coverage.

See [docs/supply-chain-rules.md](docs/supply-chain-rules.md) for the full field-by-field rulebook and [docs/architecture.md](docs/architecture.md) for the broader pipeline context.

## Project Structure

```
draftgraph/
├── config/
│   ├── default.yaml              # agent-model assignments, strategies, thresholds
│   └── prompts/                  # system prompts for each agent
├── packages/core/src/arti_core/  # the pipeline library
│   ├── orchestrator.py           # builds the task graph, drives it via Scheduler
│   ├── state.py                  # Pydantic state models (PipelineState, ArticlePlan, …)
│   ├── supply_chain.py           # publish command (job → MDX)
│   ├── agents/                   # all agent implementations
│   │   ├── base.py               # abstract Agent + robust JSON parser
│   │   ├── query_planner.py
│   │   ├── researcher.py
│   │   ├── research_merger.py
│   │   ├── planner.py
│   │   ├── section_writer.py
│   │   ├── seo_agent.py
│   │   ├── supervisor.py
│   │   ├── draft_judge.py        # competitive mode
│   │   ├── draft_merger.py       # competitive mode
│   │   ├── tone_harmonizer.py
│   │   └── image_planner.py
│   ├── models/                   # LLM provider implementations
│   │   ├── base.py               # LLMProvider ABC + usage tracking
│   │   ├── router.py             # role → provider with instance caching
│   │   ├── anthropic_provider.py
│   │   ├── openai_provider.py    # Responses API
│   │   ├── google_provider.py    # Gemini
│   │   ├── openrouter_provider.py # unified gateway (Qwen, DeepSeek, or an admin override)
│   │   └── imagen_provider.py    # image generation
│   ├── writing/
│   │   └── strategy.py           # Single / RoundRobin / Competitive strategies
│   ├── voting/
│   │   └── supervisor_voting.py  # average / unanimous / majority
│   ├── tasks/                    # task-graph pipeline (see docs/architecture.md §2)
│   │   ├── models.py             # Task / TaskType / TaskStatus
│   │   ├── scheduler.py          # dependency-aware async dispatcher + budgets
│   │   ├── handlers.py           # one handler per TaskType (the actual phase logic)
│   │   └── graph.py              # builds the seed graph from PipelineState guards
│   ├── search/
│   │   ├── tavily_search.py      # Tavily + concurrency semaphore
│   │   └── cache.py              # order-insensitive SHA256 disk cache
│   ├── jobs/
│   │   ├── registry.py           # SQLAlchemy (SQLite/Postgres): jobs, stages, gates, users, …
│   │   ├── stage_tracker.py      # async context manager per stage
│   │   └── models.py             # JobStatus, StageType, StageStatus enums
│   ├── files/
│   │   └── section_manager.py    # per-section draft file helpers
│   └── utils/
│       └── retry.py              # call_with_retry with fatal-error detection
├── packages/core/migrations/     # alembic (config: packages/core/alembic.ini)
├── packages/cli/src/arti_cli/
│   ├── __init__.py               # terminal_gates(): wires the three gates below
│   ├── main.py                   # CLI entry point (Click)
│   ├── query_review.py           # human gate 1
│   ├── human_approval.py         # human gate 2 (angle selection)
│   └── image_approval.py         # human gate 3
├── packages/web/                 # FastAPI backend/, React frontend/, tests/
├── .github/workflows/            # ci.yml (every PR and push to main)
├── deploy/                       # Dockerfile, docker-compose.yml (local stack), slack/
├── docs/
│   ├── architecture.md           # detailed design doc (start here)
│   └── supply-chain-rules.md     # MDX publishing rulebook
├── projects/                     # job output folders (gitignored)
└── data/                         # SQLite database (gitignored)
```

## Cost

Typical article costs (competitive mode, 3 writers, 3 supervisors):

| Component | Approximate Cost |
|-----------|-----------------|
| Research + Planning | ~$0.40 |
| Writing (competitive) | ~$0.35 |
| Review + Revision | ~$0.15 |
| Harmonization + SEO | ~$0.05 |
| Images (4 images) | ~$0.16 |
| **Total** | **~$1.10** |

Single-writer mode is roughly half the cost. Actual cost per run is tracked in the `jobs` table and can be estimated with `draftgraph cost <job-id>`.

## Per-Job Output Layout

Each run produces a self-contained folder under `projects/`:

```
<project>/
├── state.json                    # PipelineState snapshot, for inspection
│                                 #   (the authoritative copy lives in jobs.state)
├── config.json                   # job identity
├── plan/
│   ├── search_queries.json
│   ├── angles.json               # 3 proposed angles
│   └── chosen_plan.json          # after human picks
├── research/
│   ├── cache/<hash>.json         # SearchCache entries
│   ├── <provider>_synthesis.md   # one per researcher
│   └── merged.md                 # ResearchMerger output
├── drafts/
│   ├── v1/<section_id>.md        # first draft per section
│   ├── v2/<section_id>.md        # only revised sections
│   └── competitive/              # all drafts + judge reports (competitive mode)
├── reviews/v<n>_supervisor_<id>.json
├── seo/seo_report.json
├── final/
│   ├── article.md                # harmonized, publish-ready
│   ├── article_with_images.md    # same + image placements
│   └── metadata.json
├── images/{main.png, content_*.png, prompts.json}
└── publish/<slug>.mdx            # populated by `publish` command
```

See [docs/architecture.md](docs/architecture.md) for how each of these files is produced and consumed.

## Development

```bash
# Install everything (all three packages + dev tools), respecting uv.lock
uv sync --all-packages

# Run the full quality gate — ruff (lint + format), bandit, mypy,
# import-linter, and each package's tests (+ coverage gate)
.venv/bin/pre-commit run --all-files

# Just one package's tests, with a coverage report
.venv/bin/python -m pytest -q packages/core/tests --cov=arti_core --cov-report=term-missing
.venv/bin/python -m pytest -q packages/web/tests --cov=backend --cov-report=term-missing
```

Every commit must pass `pre-commit run --all-files`. Coverage is enforced at ≥98% separately for the core (`arti_core`) and the web backend (`backend`); the `omit` list in `pyproject.toml → [tool.coverage.run]` covers network-bound provider clients and the Postgres-only web modules, which are exercised manually rather than unit tested. The CLI package has no coverage gate — it's all terminal I/O.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same pre-commit gate on every PR, plus what a laptop may not have running: the migrations applied to an empty Postgres, the Postgres-only tests (they skip unless `AGENTIC_TEST_PG_DSN` is set — e.g. `postgresql://agentic:agentic@localhost:5432/agentic` against the dev stack's database), and a production frontend build. See [AGENTS.md](AGENTS.md) for the full contributor/agent guidelines (commit conventions, docs-with-code policy, architecture orientation).

## Author

Built by Nipuna Shanthidewa — [nipsaga.com](https://www.nipsaga.com).

## License

[Apache-2.0](LICENSE)
