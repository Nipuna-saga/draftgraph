# Agent Instructions

Instructions for any AI coding agent (Claude Code or otherwise) working in this repo.

## Mandatory quality gates

Every commit must pass `pre-commit run --all-files` before it lands. The hooks:

- **ruff** — lint (`--fix` applied automatically where possible) and formatting
  (`ruff format`, black-compatible, line length 100) — one tool for both, no separate
  black dependency
- **bandit** — security scan (`pyproject.toml` `[tool.bandit]`); false positives get a
  scoped `# nosec <code>` comment explaining *why*, never a blanket disable
- **mypy** — type checking (`pyproject.toml` `[tool.mypy]`)
- **import-linter** — package boundaries (`pyproject.toml` `[tool.importlinter]`): the
  core (`arti_core`) never imports an app; the CLI (`arti_cli`) and web app (`backend`)
  never import each other
- **pytest + coverage**, one hook per package — every suite must pass; coverage must be
  **≥ 98%** for `arti_core` and for `backend`, gated separately (`pyproject.toml`
  `[tool.coverage.run]` `omit` lists the network-bound modules — LLM/search provider
  clients, the Postgres-only web modules — excluded because they're exercised manually,
  not unit tested). The CLI package has no coverage gate: it's terminal I/O.

Run locally before committing (after `uv sync --all-packages`):

```bash
.venv/bin/pre-commit run --all-files
```

If a hook modifies files (ruff --fix, ruff-format), re-stage and re-run.

CI (`.github/workflows/ci.yml`) runs the same hooks on every PR and push to `main` — with a real Postgres,
so the `AGENTIC_TEST_PG_DSN` tests that skip locally run there — and builds the
frontend.

## Docs stay in sync with code

`README.md` and `docs/architecture.md` describe the current design;
`packages/web/README.md` covers the web app's API and configuration. Any change that alters pipeline behavior,
the task graph, the CLI surface, the API, or the deploy must update the relevant doc in
the *same* commit — not as a follow-up.

## Commit conventions

- Descriptive commit messages: explain *why*, not just *what*.
- Author as the current git user only. **Do not** add a `Co-Authored-By:` trailer.
- Prefer several focused commits over one large one when a change has distinct
  logical parts (e.g. "add scheduler" vs "wire orchestrator onto it" vs "update docs").

## Architecture orientation

One repo, three packages (uv workspace — see README "Repository Layout"):
`packages/core` is the pipeline library, `packages/cli` and `packages/web` are the two
apps built on it. Pipeline logic belongs in the core, never in an app; anything an app
needs from a human (gates) or the outside world is injected into the core, not imported
by it.

See `docs/architecture.md` §2 for the task-graph pipeline (scheduler + typed tasks +
handlers), which replaced the earlier fixed 8-phase orchestrator. New pipeline
behavior should be added as a task type + handler in `packages/core/src/arti_core/tasks/`, not as a new
`Orchestrator` method.
