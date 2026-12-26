# draftgraph — Design & Architecture

A detailed walkthrough of the multi-agent pipeline, its state model, persistence, and extension points.

This document is written against the pipeline core's source tree, `packages/core/src/arti_core/` (paths below are relative to it unless they name another package). Quick references such as file paths use `file_path:line_number` notation so you can jump straight to the code.

---

## 1. System Overview

draftgraph is an async Python pipeline that turns a topic string into a research-backed, publish-ready article (optionally with images and an MDX export).

At a high level, the system is composed of four layers:

```
┌─────────────────────────────────────────────────────────────┐
│  Apps — each injects its own human gates into the core      │
│  CLI: arti_cli/main.py (run / resume / publish / jobs / …)  │
│  Web: backend/ (FastAPI API + queue worker)                 │
└──────────────────────────┬──────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────┐
│  Orchestrator  —  arti_core/orchestrator.py                 │
│  builds a task graph, drives it via Scheduler (tasks/)      │
│  3 human gates, DB-tracked stages, resumable                │
└────┬──────────────────┬──────────────────┬──────────────────┘
     │                  │                  │
     ▼                  ▼                  ▼
┌─────────┐      ┌─────────────┐    ┌──────────────┐
│ Agents  │      │ ModelRouter │    │ Job Registry │
│ agents/ │      │ models/     │    │ jobs/        │
│         │      │ router.py   │    │ registry.py  │
└────┬────┘      └──────┬──────┘    └──────┬───────┘
     │                  │                  │
     ▼                  ▼                  ▼
┌─────────┐      ┌─────────────┐    ┌──────────────┐
│ Prompts │      │ LLM         │    │ SQLite:      │
│ config/ │      │ Providers   │    │ jobs, stages │
│ prompts │      │ (5 vendors) │    │              │
└─────────┘      └─────────────┘    └──────────────┘
```

Guiding principles:

- **Decouple search from thinking.** Tavily fetches sources once; all researchers read the same content and produce independent syntheses.
- **Checkpoint everything.** After every phase `state.save_to(project_path)` writes `state.json`, so a crash or `Ctrl+C` never loses more than one stage.
- **Fail forward, not back.** Each phase has provider fallbacks, retry with exponential backoff, and graceful degradation (e.g. an empty researcher is dropped from the merge).
- **Humans in the loop at the expensive moments.** Three gates — query review, angle selection, image approval — sit exactly where a wrong autopilot decision burns the most tokens.

---

## 2. The Pipeline

The pipeline is a **dependency-aware task graph**, not a hardcoded sequence of method calls. `Orchestrator._run_pipeline` (`arti_core/orchestrator.py:119`) builds a seed graph of typed `Task`s (`arti_core/tasks/graph.py → build_seed_graph`) and hands it to a `Scheduler` (`arti_core/tasks/scheduler.py`), which dispatches every task whose dependencies are satisfied, up to a concurrency cap, until nothing is left runnable.

This replaced an earlier fixed 8-phase orchestrator (each phase a hardcoded `_phase_*` method). The task-graph design exists so that **dynamic, reactive work — an agent deciding it needs more of something — can enter the graph as an emitted task**, instead of requiring a new hardcoded special case in the orchestrator. The review→revision loop (below) is the first and, so far, only user of this: a failed review round emits a `REVISE_SECTIONS` task plus the next `REVIEW_ROUND` task, rather than looping in Python.

### Task types and their handlers

Each `TaskType` maps to a handler function in `arti_core/tasks/handlers.py` — a free function taking `(task, state, ctx)`, where `ctx: HandlerContext` carries everything the handler needs (router, tracker, search client, human-gate callbacks, logging helpers) without depending on the `Orchestrator` class. That's the seam that would let handlers move to separate worker processes later without changing their code.

| TaskType | Handler | Primary agents | Tracked stage types |
|---|---|----|--------------------|
| `PLAN_QUERIES` | `handle_plan_queries` | QueryPlanner | `QUERY_PLANNING` |
| `QUERY_GATE` | `handle_query_gate` | human gate 1 | `QUERY_REVIEW` |
| `SEARCH` | `handle_search` | Tavily (cache-checked) | `RESEARCH` |
| `RESEARCH` | `handle_research` | Researcher (one per provider) | `RESEARCH` |
| `RESEARCH_GAP` | *(not implemented yet)* | — | — |
| `MERGE_RESEARCH` | `handle_merge_research` | ResearchMerger | `RESEARCH_MERGE` |
| `PROPOSE_ANGLES` | `handle_propose_angles` | Planner (+ `planner_fallback`) | `PLANNING` |
| `ANGLE_GATE` | `handle_angle_gate` | human gate 2 | `HUMAN_APPROVAL` |
| `BUILD_PLAN` | `handle_build_plan` | Planner | `PLANNING` |
| `WRITE_SECTIONS` | `handle_write_sections` | configured `WritingStrategy` (see §5) | `WRITING` |
| `SEO` | `handle_seo` | SEOAgent | `SEO` |
| `REVIEW_ROUND` | `handle_review_round` | Supervisor×3 → voting | `REVIEW` |
| `REVISE_SECTIONS` | `handle_revise_sections` | SectionWriter re-runs | `REVISION` |
| `HARMONIZE` | `handle_harmonize` | ToneHarmonizer | `HARMONIZE` |
| `IMAGES` | `handle_images` | ImagePlanner → human gate 3 → ImagenProvider | `IMAGE_PLANNING`, `IMAGE_GENERATION` |
| `EXPORT` | `handle_export` | writes metadata | `EXPORT` |

`RESEARCH_GAP` is defined but has no handler yet — it's the intended extension point for a research merger that detects thin coverage and emits a targeted follow-up search, using the same emission mechanism the review loop already demonstrates. `build_handlers()` in `handlers.py` deliberately omits it; `Scheduler` would raise `SchedulerError` if a `RESEARCH_GAP` task were ever seeded without a handler registered.

### Seeding, dependencies, and resume

`build_seed_graph(state, researchers)` constructs the full graph up front, wiring `depends_on` edges to match the flow above (e.g. `merge_research` depends on every per-provider `research:<role>` task). **Guard flags on `PipelineState`** (`state.queries_approved`, `state.merged_research`, etc. — unchanged from the previous design) decide which tasks are seeded as already `COMPLETED` rather than `PENDING`. This is what makes `resume` idempotent: the same guards that drove the old phase-skip `if` checks now drive which nodes of the graph start pre-completed. `--from <stage>` (`arti_cli/main.py`) still works exactly as before — it resets guard fields in memory, and the freshly-built seed graph reflects that reset.

The scheduler also writes the live task list back onto `state.tasks` after every task completes (`Orchestrator._checkpoint_factory`, which awaits `_persist`), so the stored checkpoint carries a full snapshot of the graph's progress — this is what the web app's task-tree view reads. The guard flags remain the authoritative source for what resume actually *skips*.

### Three human gates

Modeled as tasks like any other (`QUERY_GATE`, `ANGLE_GATE`, and the gate inside `IMAGES`), so the scheduler naturally parks on them — downstream tasks simply aren't ready until the gate task completes.

1. **Query review** (`arti_cli/query_review.py`) — the user can add or drop search queries before Tavily burns credits. State transitions to `JobStatus.AWAITING_INPUT` while waiting.
2. **Angle approval** (`arti_cli/human_approval.py`) — the planner proposes 3 angles; the user picks one. This single decision shapes voice, audience, and section outline for the rest of the run.
3. **Image approval** (`arti_cli/image_approval.py`) — the user sees generated prompts and can approve, regenerate, or cancel image generation. Regeneration loops inside `handle_images` without re-running anything upstream.

Each gate uses `registry.update_job_status(AWAITING_INPUT)` so `jobs` listings correctly reflect why a run is paused.

### Writing + SEO run concurrently, not sequentially

`WRITE_SECTIONS` and `SEO` both depend only on `BUILD_PLAN`, so the scheduler runs them in parallel rather than needing an explicit `asyncio.gather`. `SEO` is `critical=False` in the seed graph — a supervisor failure there is logged and non-fatal, matching the old behavior. After writing, `handle_write_sections` calls `ctx.assemble_draft(state)` to concatenate sections in plan order into `state.assembled_draft`.

### Review + Revision: the emission-driven loop

```
handle_review_round(round=N):
    run all supervisors in parallel            # 3 LLMs, blind reviews
    vote = SupervisorVoting.aggregate(verdicts)
    if vote.overall_approved or N == max_revisions:
        state.revision_complete = True
        return None                             # no new tasks — loop ends
    emit: REVISE_SECTIONS(round=N), REVIEW_ROUND(round=N+1, blocks=["harmonize"])
```

`REVIEW_ROUND` is the task that emits its own successor — there's no Python `for` loop; each round is a fresh task the previous round's handler creates. `Task.blocks=["harmonize"]` is how the emitted next-round task inserts itself *before* an already-seeded downstream task: the scheduler appends the new task's id to `harmonize`'s `depends_on` at emission time, so harmonize can't start until the whole revision chain resolves. Two backstops cap the loop regardless of what the handler does: `max_revision_rounds` in the handler itself, and `Budgets.max_tasks_per_type` on the scheduler (`REVIEW_ROUND` and `REVISE_SECTIONS` are both capped at `Orchestrator._run_pipeline`'s call site).

Key detail unchanged from before: the revision writer uses the **same role** that originally wrote the section (tracked in `state.section_writer_assignments`) unless that role was `draft_merger`/`draft_judge`, in which case it falls back to `section_writer`. This preserves voice consistency across rounds. The writer sees the full combined feedback from every supervisor that flagged the section, its own previous version, and all other sections as read-only context.

### The scheduler itself

`Scheduler.run` (`arti_core/tasks/scheduler.py`) is a small (~200 line) async loop:

- **Readiness**: a `PENDING` task is ready once every dependency is terminal, and every *critical* dependency specifically reached `COMPLETED`. A non-critical dependency failing doesn't block dependents — this is how three researchers can run with one allowed to fail without stalling the merge.
- **Cascade cancellation**: a `PENDING` task whose *critical* dependency failed or was cancelled is itself marked `CANCELLED`. In practice, a critical task's failure raises immediately out of `run()` (see below), so this mainly matters for graphs with independent critical branches — not yet exercised by this pipeline's mostly-linear shape, but exercised directly in `tests/test_scheduler.py`.
- **Failure semantics**: `_on_failure` retries up to `Task.max_attempts`; on final failure, a `critical=True` task's exception propagates out of `run()` immediately (aborting the job), while a `critical=False` task's failure is logged and swallowed.
- **Resource semaphores**: `Task.resource` (e.g. a model name) forces same-resource tasks to run serially — replaces the old ad hoc "are these researchers on the same model" check with a per-resource `asyncio.Semaphore(1)`.
- **Budgets** (`Budgets` dataclass): `max_tasks_per_type`, `max_emission_depth`, `max_total_tasks` are enforced at emission time in `_emit()` — a misbehaving handler can't grow the graph without bound.
- **Deadlock detection**: if the loop runs out of dispatchable tasks while some remain `PENDING` (a dependency cycle, or a task depending on itself), `Scheduler` raises `SchedulerError` rather than silently returning.

---

## 3. State Model

`PipelineState` (`arti_core/state.py:84`) is a Pydantic v2 model serialized to `<project_path>/state.json` after every phase. The fields fall into three groups:

**Identity & metadata**
- `job_id`, `topic`, `preferences`, `project_path`
- `status: PipelineStatus`, `current_version`, `error`

**Phase outputs (the data plane)**
- `search_queries`, `queries_approved`
- `raw_research: dict[provider_name → notes]`, `merged_research`
- `proposed_angles`, `chosen_angle_id`, `plan: ArticlePlan`
- `sections: dict[section_id → current content]`
- `section_drafts: dict[section_id → list[SectionDraft]]` (competitive mode only)
- `section_writer_assignments: dict[section_id → writer role]`
- `assembled_draft`, `seo_report`
- `supervisor_verdicts`, `sections_to_revise`, `revision_history`, `revision_complete`
- `final_article`, `metadata`
- `image_prompts`, `image_prompts_approved`, `generated_images`, `article_with_placeholders`

**Nested types**
- `ArticlePlan`: chosen_angle + headline_options + sections + voice_guide + total_target_words
- `SectionPlan`: id, title, key_points, estimated_words, assigned_model
- `SectionDraft`: writer_role, content, optional score (filled by judge in competitive mode)
- `SupervisorVerdict`: supervisor_id, section_id, score, verdict, feedback, plan_adherence
- `ImagePrompt` / `GeneratedImage`: prompt metadata + file names

### The "guard flag" pattern

Each phase has a specific `PipelineState` field it writes to. That same field is checked by the orchestrator as an "already done" flag. For resume, you can reset flags in memory (e.g. `state.final_article = ""` forces harmonize to re-run) — see `_reset_stage` in `arti_cli/main.py`.

---

## 4. Job Registry (SQLite)

The registry (`arti_core/jobs/registry.py`) is the source of truth for "what happened" across runs. It persists:

### Schema

```sql
jobs(id, short_id, topic, preferences, project_path, status,
     current_stage, created_at, updated_at, completed_at, error,
     config_snapshot, tags, total_tokens_used, total_api_calls,
     revision_count, final_score)

stages(id, job_id → jobs, stage_type, stage_label, status,
       started_at, completed_at, duration_seconds, attempt_number,
       agent_role, model_used, tokens_used, input_hash,
       output_path, error, metadata, created_at)

```

(An earlier `stage_attempts` table and its `record_attempt`/`get_attempts` methods were removed — nothing ever wrote to that table; per-task retry state now lives on `Task.attempts` in the scheduler instead.)

### Stage tracker

`StageTracker` (`arti_core/jobs/stage_tracker.py`) wraps every agent call in an async context manager:

```python
async with tracker.track(StageType.RESEARCH, "Research (google)", agent_role="researcher_2") as ctx:
    state = await agent.run(state)
    ctx.set_output(output_path="research/google_synthesis.md")
```

The tracker:
1. Creates a `stages` row with `status=RUNNING` on enter
2. Runs the coroutine
3. On success, stamps `completed_at`, records token usage, saves `output_path`
4. On failure, logs the error and marks the stage `FAILED`

It also exposes `track_parallel(tasks)` — a convenience wrapper around `asyncio.gather(..., return_exceptions=True)` that tracks each coroutine as its own stage. Task handlers in `arti_core/tasks/handlers.py` use this the same way the old `_phase_*` methods did; the `stages` table is a parallel audit trail to the scheduler's own `Task` list, not a replacement for it.

### Resume logic

`registry.get_resume_point(job_id)` (via `StageTracker`) returns the first incomplete stage type: a `FAILED` or `RUNNING` (interrupted) stage, a `PENDING` stage that never started, or `HUMAN_APPROVAL` if the job is `AWAITING_INPUT`. `Orchestrator.resume` uses this only to decide *whether* to resume at all (`None` or `EXPORT` means nothing to do); the actual resume mechanics are the guard-flag-driven seed graph described in §2 — `resume()` just calls `run()` again, and the freshly-built graph naturally skips whatever the guards say is already done. `--from <stage>` (`arti_cli/main.py`) resets the relevant guard flags in memory first, so the next seed graph regenerates from an earlier point.

---

## 5. Writing Strategies

`WritingStrategy` (`arti_core/writing/strategy.py`) is an abstract base with three implementations, selected by `config/default.yaml → writing.strategy`.

### 5.1 `SingleWriterStrategy`

- One writer (`section_writer`) drafts every section in parallel.
- On failure, falls back to `section_writer_fallback` if configured.
- `state.section_writer_assignments[section_id] = "section_writer"` (or `"section_writer_fallback"` after retry).

This is the cheapest strategy.

### 5.2 `RoundRobinStrategy`

- Sections are distributed across the writers listed under `writing.round_robin.writers`.
- Each section is assigned by index: `writer_roles[i % n_writers]`.
- On failure, the next writer in the cycle retries the failed section.

Good when you want stylistic diversity but don't want every model writing every section.

### 5.3 `CompetitiveStrategy`

This is the richest (and most expensive) mode.

**Phase A — Parallel drafts.** Every writer in `writing.competitive.writers` drafts **every** section. Each draft is written to `drafts/competitive/<section_id>_<writer_role>.md` and stored on `state.section_drafts[section_id]` as a `SectionDraft`.

Writers call `agent.generate()` (which returns the text without touching `state.sections`) rather than `agent.run()`, so drafts don't overwrite each other.

**Phase B — Resolution.** Two resolution modes:

- `resolution: "judge"` — `DraftJudgeAgent` picks the best draft per section and returns a ranking with strengths/weaknesses. The winner fills `state.sections`. A judge report is saved to `drafts/competitive/<section_id>_judge_report.md`.
- `resolution: "merge"` — `DraftMergerAgent` combines the best parts of all drafts into a single merged section. The merged section is saved to `drafts/v<version>/<section_id>.md`.

If only one draft exists (e.g. N-1 writers failed), the one draft is used directly and no judge/merger is called.

---

## 6. Supervisor Voting

`SupervisorVoting` (`arti_core/voting/supervisor_voting.py`) aggregates per-supervisor verdicts into a pass/fail decision per section. Each supervisor scores every section 0–10 across four dimensions (plan adherence, quality, accuracy, flow) and emits a verdict of `approve` or `revise`.

Crucially, **supervisors don't see each other's reviews** — they run in parallel and are aggregated only after all results arrive. This is blind peer review.

### Strategies

| Strategy | Section passes if… |
|----------|-------------------|
| `average` (default) | mean score ≥ `supervisor_approval_threshold` |
| `unanimous` | every supervisor emitted `"approve"` |
| `majority` | more than 50% emitted `"approve"` |

The aggregator returns:

```python
{
    "overall_approved": bool,                    # all sections pass
    "section_results": {                         # per section
        section_id: {
            "approved": bool,
            "avg_score": float,
            "individual_scores": [float, ...],
            "combined_feedback": "...",          # pipe-joined across supervisors
        },
    },
    "sections_to_revise": [...],
    "sections_approved": [...],
}
```

Configured via `pipeline.voting_strategy` and `pipeline.supervisor_approval_threshold` in `config/default.yaml`.

---

## 7. ModelRouter & Providers

### Router

`ModelRouter` (`arti_core/models/router.py:21`) owns exactly one provider instance per unique `(provider_name, model)` pair. Multiple agent roles using the same model share the same instance — so token usage aggregates correctly for cost reporting.

Key methods:
- `get_provider(role)` → `LLMProvider` instance
- `get_model(role)` → model string (e.g. `"claude-sonnet-4-6"`)
- `get_fallback(role)` → optional `(provider, model)` tuple from `fallback` block in config
- `has_role(role)` → bool, used to gate optional roles
- `get_usage()` → per-provider token totals for the session

### Provider interface

`LLMProvider` (`arti_core/models/base.py:38`) is an abstract class. Concrete implementations live in `arti_core/models/*_provider.py`:

| Provider | Env var | Notes |
|----------|---------|-------|
| AnthropicProvider | `ANTHROPIC_API_KEY` | Messages API, token usage from `response.usage` |
| OpenAIProvider | `OPENAI_API_KEY` | Uses Responses API (supports native search on some models) |
| GoogleProvider | `GOOGLE_API_KEY` | Gemini; may hit safety filters on sensitive topics |
| OpenRouterProvider | `OPENROUTER_API_KEY` | Unified gateway to many providers (Qwen, DeepSeek, or any admin-configured override) — `model` is OpenRouter's own id format, e.g. `qwen/qwen3.6-plus` |
| ImagenProvider | `GOOGLE_API_KEY` | Gemini Flash image generation (not used as an LLMProvider) |

All providers expose `complete(system_prompt, user_prompt, temperature, max_tokens, json_mode)` and track cumulative `_input_tokens` / `_output_tokens` / `_calls` via `_record_usage()`. Anthropic is the exception on `temperature`: it's accepted but not sent, since Anthropic deprecated sampling parameters and SDK 1.x removed them from `messages.create()`.

### Fallback handling

Two complementary fallback mechanisms exist:

1. **Config-level per-role fallback** — add a `fallback:` block to any agent role in `default.yaml`. `router.get_fallback(role)` returns the backup provider. Used inside `call_provider_with_retry` (`arti_core/utils/retry.py:90`).

2. **Orchestrator-level hardcoded fallbacks** — the planner tries `planner_fallback` if it fails (e.g. Anthropic 529). The writing strategies retry failed sections with `section_writer_fallback` or the next writer in a round-robin cycle.

### Retry logic

`call_with_retry` (`arti_core/utils/retry.py:29`) implements exponential backoff: 1s → 2s → 4s → … capped at 30s. It distinguishes **fatal** errors (auth, invalid key, context length, not found) from transient ones and bails immediately on fatals instead of retrying three times.

---

## 8. Search Layer

### Tavily

`TavilySearch` (`arti_core/search/tavily_search.py`) uses `AsyncTavilyClient` with a semaphore to cap concurrency (`max_concurrent=3` by default). Every query is run with `include_raw_content=True` and `search_depth="advanced"`.

- `search(query, max_results)` → `ResearchContext` (sources + concatenated raw markdown).
- `multi_search(queries, max_results_per_query)` → runs all queries concurrently, deduplicates by URL, sorts by relevance score, and returns one combined `ResearchContext`.

### Disk cache

`SearchCache` (`arti_core/search/cache.py`) is a file-based cache keyed by the SHA256 of the normalized query list:

```
<project>/research/cache/<16-char-hex>.json
```

The key is order-insensitive (queries are lowercased, stripped, and sorted before hashing) so re-running the same set of queries always hits the same file. On cache hit, the orchestrator logs `Search cache hit — skipping Tavily.` and loads the cached `ResearchContext` with `cached=True`.

Caching is per-project (cache lives inside the job folder), so each job has an isolated cache that survives resumes but doesn't bleed between runs.

---

## 9. Agents

Every agent subclasses `Agent` (`arti_core/agents/base.py:14`) which handles:
- Loading the system prompt from `config/prompts/<role>.txt` (or a custom name)
- Resolving `self.provider` and `self.model` via `ModelRouter`
- Robust JSON parsing in `_parse_json()` (strips markdown fences, extracts outermost `{...}`, raises with a clear error on truncation)

| Agent | File | Prompt file | Default role → provider | Responsibility |
|-------|------|-------------|-------------------------|----------------|
| QueryPlannerAgent | `query_planner.py` | `query_planner.txt` | `query_planner` → anthropic | Generate 5–10 search queries from topic. Injects today's date into the user prompt to avoid training-cutoff bias. |
| ResearcherAgent | `researcher.py` | `researcher.txt` | `researcher_1/2/3` → openrouter (qwen)/google/openai | Synthesize the search results into structured notes. Every source is included: its key passages first, then page text, sharing ~120K chars fairly between sources. All researchers read the same source material. |
| ResearchMergerAgent | `research_merger.py` | `research_merger.txt` | `research_merger` → openai | Merge 3 independent research notes into one canonical research doc, flagging consensus, contradictions, and unique insights. |
| PlannerAgent | `planner.py` | `planner.txt` | `planner` → anthropic | Two calls: `propose_angles()` (returns 3 `AngleOption`s) and `build_plan()` (returns `ArticlePlan` with sections + voice_guide). |
| SectionWriterAgent | `section_writer.py` | `section_writer.txt` | `section_writer` → google | Draft or revise a single section. Injects today's date header so writers don't fight their training data on recent events. |
| SEOAgent | `seo_agent.py` | `seo_agent.txt` | `seo_agent` → anthropic | Generate SEO report (primary/secondary keywords, meta description, title tag, internal link suggestions). Runs in parallel with writing. |
| SupervisorAgent | `supervisor.py` | `supervisor.txt` | `supervisor_1/2/3` → anthropic/google/openai | Review the assembled draft; score every section on 4 dimensions; emit `SupervisorVerdict` per section. |
| DraftJudgeAgent | `draft_judge.py` | `draft_judge.txt` | `draft_judge` → anthropic | Competitive mode only. Rank drafts for a section and pick a winner with strengths/weaknesses. |
| DraftMergerAgent | `draft_merger.py` | `draft_merger.txt` | `draft_merger` → openai | Competitive mode only. Combine the best parts of multiple drafts into one. |
| ToneHarmonizerAgent | `tone_harmonizer.py` | `tone_harmonizer.txt` | `tone_harmonizer` → google | Smooth transitions and unify voice across the final assembled draft. Writes `final/article.md`. |
| ImagePlannerAgent | `image_planner.py` | `image_planner.txt` | `image_planner` → anthropic | Generate detailed image prompts and insert `<!-- IMAGE:id -->` tags at sensible spots in the article. |

Provider assignments are not fixed — they come from `config/default.yaml`. The router and retry utility make it trivial to swap providers for any role without touching agent code.

---

## 10. File & Project Layout

Each job has a self-contained project directory under `projects/`:

```
projects/<timestamp>_<topic_slug>/
├── state.json                        # PipelineState checkpoint
├── config.json                       # job identity (topic, preferences)
├── plan/
│   ├── search_queries.json           # QueryPlanner output
│   ├── angles.json                   # 3 proposed angles
│   └── chosen_plan.json              # ArticlePlan after human picks
├── research/
│   ├── cache/<hash>.json             # SearchCache
│   ├── raw_pages/                    # per-source markdown dumps (optional)
│   ├── <provider>_synthesis.md       # one per researcher
│   └── merged.md                     # ResearchMerger output
├── drafts/
│   ├── v1/<section_id>.md            # first draft per section
│   ├── v2/<section_id>.md            # only revised sections
│   └── competitive/                  # competitive mode: all drafts + judge reports
├── reviews/
│   └── v<n>_supervisor_<id>.json     # supervisor verdicts per round
├── seo/
│   └── seo_report.json
├── final/
│   ├── article.md                    # harmonized, publish-ready
│   ├── article_with_images.md        # same + image placements
│   └── metadata.json                 # word count, scores, revision rounds
├── images/
│   ├── prompts.json
│   ├── main.png
│   ├── content_1.png
│   └── …
└── publish/                          # populated by the publish command
    ├── <slug>.mdx
    └── images/<slug>/…
```

Each agent/handler writes its own output files directly for locality (e.g. `research/<provider>_synthesis.md`, `plan/chosen_plan.json`).

`state.json` is still written from `PipelineState.save_to()` so a project folder stays inspectable on its own, but it is **no longer the authoritative checkpoint** — that now lives in the `jobs.state` column (`Orchestrator._persist`). The move means the web tier and the worker share one copy under transactional control instead of two processes doing read-modify-write on a file across machines, and it lets the API serve a job's task graph with no access to the worker's filesystem. `resume` reads the database, falling back to `state.json` only for jobs last checkpointed before the change.

---

## 11. Publish Pipeline (Supply Chain)

`SupplyChainPublisher` (`arti_core/supply_chain.py:74`) is a deterministic, mostly non-LLM transformer that turns a completed project folder into a publish-ready MDX file. It is NOT an `Agent` subclass — no prompts, no system messages, just data shuffling. The one LLM call is optional: mapping SEO keywords to tags from a fixed vocabulary.

### Input

- `plan/chosen_plan.json` — title, headlines, chosen angle, voice guide
- `seo/seo_report.json` — keywords, meta description, title tag (normalized across multiple shapes)
- `state.json` — preferences (style, word count)
- `final/article_with_images.md` if it exists, else `final/article.md`

### Transformations

1. **Slug** (`_generate_slug`) — lowercase the SEO title, replace spaces with hyphens, strip non-alphanumerics, collapse double-hyphens, truncate to 60 chars on a word boundary.
2. **Tags** (`_derive_tags`) — pass SEO keywords to an LLM with a system prompt listing the fixed `TAG_VOCABULARY` (31 slugs including `"general"` as the fallback). The LLM picks 2–5; anything outside the vocabulary is filtered out. On LLM error, silently fall back to `["general"]`.
3. **Keywords** — flatten primary + secondary keywords in order.
4. **Excerpt / meta description** — prefer SEO `meta_description.suggested`; fall back to the first real sentence of the article body (skipping image markdown, headings, and dividers).
5. **Reading time** — `ceil(word_count / 230)`.
6. **Body processing** (`_process_body`) — rewrite `../images/X.png` paths to `/images/articles/<slug>/X.png` (or the job's `publish/images/<slug>/` when no `--output-dir`) and downgrade any `#`/`##` headings to `###` so the page title (h1) stays unique on the rendered page.
7. **Image copy** — copy everything in `<project>/images/` except `prompts.json` to the destination.
8. **Validation** (`_validate`) — check required frontmatter fields, reject h1/h2 that slipped through, warn on short/long articles, warn on empty tag lists.

### Output modes

```bash
# Default: write into the job folder
draftgraph publish <job-id>
#   → <project>/publish/<slug>.mdx
#   → <project>/publish/images/<slug>/

# Write into a site repo
draftgraph publish <job-id> --output-dir /path/to/blog-site
#   → <site>/content/articles/<slug>.mdx
#   → <site>/public/images/articles/<slug>/
```

When `--output-dir` is given, `_scan_existing_articles()` reads existing MDX files in the site to detect duplicate slugs and warn about new tags that aren't already used.

### Tag vocabulary

The 31-tag list lives in `TAG_VOCABULARY` at `arti_core/supply_chain.py:27`. Editing it is the only supported way to add tags — the LLM can never invent new ones because the validator filters unknown values out before returning.

See `docs/supply-chain-rules.md` for the full field-by-field specification.

---

## 12. CLI Commands

All commands live in `arti_cli/main.py` as Click subcommands. Every command that hits the registry calls `registry.initialize()` first to ensure the SQLite schema exists.

| Command | Purpose |
|---------|---------|
| `run <topic>` | Create a new job and run the full pipeline. Flags: `--words`, `--style`, `--main-image`, `--content-images N`, `--image-style`. |
| `resume <job-id>` | Load `state.json` and continue. Flags: `--from {images,harmonize,export}` forces re-running from that stage; `--archive` moves old output to `archive/<timestamp>/` first. |
| `publish <job-id>` | Transform a completed job into MDX. Flag: `--output-dir`. |
| `jobs` | List recent jobs. Flags: `--status`, `--tag`, `--limit`. |
| `status <job-id>` | Show a job's stage timeline, tokens, and error. |
| `cost <job-id>` | Estimate USD spend from tracked token usage. |
| `tag <job-id> <tag>…` | Add tags to a job (for `--tag` filters). |
| `export <job-id> [--output]` | Export `final/article.md` to a given path. |
| `delete <job-id> [--files]` | Delete a job from the registry; `--files` also removes the project folder. |
| `validate` | Ping every configured provider to confirm API keys and model IDs before you spend tokens on a real run. |

Partial job IDs are supported throughout — the registry matches any unique prefix of `short_id` or `id`.

---

## 13. Configuration Reference

`config/default.yaml` is the single source of truth for model assignments, strategies, and pipeline knobs.

```yaml
agents:
  <role_name>:
    provider: anthropic|openai|google|openrouter
    model: <model-id>                 # validated by `draftgraph validate`
    fallback:                         # optional; consumed by call_provider_with_retry
      provider: ...
      model: ...

writing:
  strategy: single | round_robin | competitive
  round_robin:
    writers: [section_writer, section_writer_2, section_writer_3]
  competitive:
    writers: [...]
    resolution: judge | merge
    judge_role: draft_judge
    merger_role: draft_merger

pipeline:
  max_revisions: 3                    # cap on review → revision loops
  supervisor_approval_threshold: 8.0  # score out of 10 for "average" strategy
  voting_strategy: average | unanimous | majority
  parallel_writers: true
  parallel_research: true

article:
  default_word_count: 2000
  default_style: storytelling

search:
  provider: tavily
  max_results_per_query: 5
  search_depth: basic | advanced
  cache_results: true
  fallback_to_native: true
```

---

## 14. Failure Modes & Recovery

| Failure | Handling |
|---------|----------|
| Tavily search fails | Raises up — run fails. Resume replays only the search phase (cache intact). |
| Researcher returns empty/filtered content | Dropped from `state.raw_research` before merge; logged as warning. Merger proceeds with remaining researchers. |
| All researchers fail | `RuntimeError("All researchers failed — no research notes to merge.")` — hard fail. |
| Planner (Anthropic) hits 529 overloaded | Retries via `planner_fallback` (OpenAI) if configured. |
| Section writer fails | `SingleWriterStrategy` retries with `section_writer_fallback`; `RoundRobinStrategy` tries the next writer in the cycle. |
| Supervisor fails | Logged; that supervisor's vote is simply absent. Voting still aggregates the remaining verdicts. |
| SEO agent fails | Non-fatal. Logged. `state.seo_report` stays empty. Publish falls back to deriving from the chosen plan. |
| Image generation fails for one prompt | Logged; the other images still save. `article_with_images.md` is still written. |
| Ctrl+C mid-run | State is saved; job moves to `PAUSED`. `draftgraph resume <id>` continues. |
| Process crash | Last `state.json` wins; `stages` table and `state.tasks` snapshot both show where the failure was. |
| Dependency cycle in a task graph (should never happen in the seed graph, but relevant if you add emission logic) | `Scheduler` detects no dispatchable tasks remain while some stay `PENDING` and raises `SchedulerError` rather than hanging. |
| Transient API error (non-fatal) | `call_with_retry` retries up to 3 times with exponential backoff. |
| Fatal API error (auth, invalid key, context length) | `_is_fatal` detects it and raises immediately — no retry. |

---

## 15. Extension Points

- **Add a new LLM provider.** Create `arti_core/models/foo_provider.py` subclassing `LLMProvider`, implement `complete()`, `validate()`, `estimate_tokens()`. Register it in `ModelRouter._create_provider()`. Add `FOO_API_KEY` to `.env`.
- **Add a new agent role.** Write `arti_core/agents/foo.py` subclassing `Agent`, create `config/prompts/foo.txt`, add the role to `config/default.yaml`, then either call it from an existing handler in `arti_core/tasks/handlers.py`, or add a new `TaskType` + handler and wire it into `arti_core/tasks/graph.py`'s seed graph (or emit it dynamically from another handler, as the review loop does).
- **Add a writing strategy.** Subclass `WritingStrategy` in `arti_core/writing/strategy.py` and register it in `WritingStrategy.from_config()`.
- **Add a voting strategy.** Add a `_foo_strategy()` method to `SupervisorVoting` and dispatch to it from `aggregate()`.
- **Add a tag.** Edit `TAG_VOCABULARY` in `arti_core/supply_chain.py`.
- **Add a CLI command.** Add a `@main.command()` in `arti_cli/main.py`.
