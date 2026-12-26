# draftgraph — User Manual

## Installation & Setup

```bash
# Install dependencies (from the repo root)
uv sync --all-packages

# Copy and fill in your API keys
cp .env.example .env
```

Required keys in `.env`:

| Key | Used by |
|-----|---------|
| `ANTHROPIC_API_KEY` | Claude (planner, supervisors, image planner, …) |
| `OPENAI_API_KEY` | GPT models (writers, research merger, …) |
| `GOOGLE_API_KEY` | Gemini + Imagen (researchers, harmonizer, image gen) |
| `OPENROUTER_API_KEY` | Any role configured with `provider: openrouter` — in the default config, Qwen as a researcher and the fallback writer |
| `TAVILY_API_KEY` | Web search |

Verify everything is wired up before your first run:

```bash
draftgraph validate
```

---

## Commands

### `run` — Start a new article job

```bash
draftgraph run "TOPIC" [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--words INTEGER` | `1200` | Target word count |
| `--style TEXT` | `informative` | Writing style (see styles below) |
| `--main-image` | off | Generate a hero/title image (Google Imagen) |
| `--content-images INTEGER` | `0` | Number of in-body content images to generate |

**Style presets:** `informative`, `conversational`, `technical`, `storytelling`
You can also pass any custom style string, e.g. `--style "sherlock holmes mystery"`.

**Examples:**

```bash
# Basic article
draftgraph run "Why cats are better friends than humans"

# Long-form storytelling piece
draftgraph run "The history of jazz" --words 3000 --style storytelling

# With images
draftgraph run "How dogs understand human emotions" \
  --words 2000 \
  --main-image \
  --content-images 3

# Custom config file
draftgraph --config my-config.yaml run "My topic"
```

**Human approval gates** — the pipeline will pause and ask you to:
1. Review/edit the generated search queries before searching
2. Choose one of three proposed article angles
3. (If images requested) Review, edit, or regenerate image prompts before generating

---

### `resume` — Resume or re-run a job

```bash
draftgraph resume JOB_ID [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--from STAGE` | Force-restart from a specific stage (see stages below) |
| `--archive` | Move old output to `archive/<timestamp>/` before regenerating (use with `--from`) |

**Resumable stages:**

| Stage | What it redoes |
|-------|---------------|
| `images` | Re-plans image prompts → approval gate → regenerates images |
| `harmonize` | Re-runs tone harmonization → images → export |
| `export` | Rewrites `final/metadata.json` only |

**Examples:**

```bash
# Resume a paused/failed job
draftgraph resume 8be8678c

# Redo images only (article unchanged)
draftgraph resume 8be8678c --from images

# Redo images, archive the old ones first
draftgraph resume 8be8678c --from images --archive

# Redo from harmonization onwards
draftgraph resume 8be8678c --from harmonize

# Redo harmonization, archive old final article
draftgraph resume 8be8678c --from harmonize --archive
```

> **Note:** Using `--from` always skips the research, planning, writing, and review phases — those results are reused from the checkpoint.

---

### `jobs` — List jobs

```bash
draftgraph jobs [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--status STATUS` | Filter by status: `created`, `running`, `paused`, `awaiting_input`, `completed`, `failed`, `cancelled` |
| `--tag TEXT` | Filter by tag |
| `--limit INTEGER` | Max rows to show (default: 20) |

```bash
draftgraph jobs
draftgraph jobs --status completed
draftgraph jobs --tag seo --limit 5
```

---

### `status` — Detailed job info

```bash
draftgraph status JOB_ID
```

Shows job metadata (status, stage, tokens used, revision count, score) and a table of every pipeline stage with its duration and token usage.

---

### `export` — Export the final article

```bash
draftgraph export JOB_ID [--output PATH]
```

Without `--output`, prints the article to stdout.

```bash
# Print to terminal
draftgraph export 8be8678c

# Save to file
draftgraph export 8be8678c --output ./article.md
```

---

### `cost` — Estimated API cost

```bash
draftgraph cost JOB_ID
```

Shows total tokens used and an estimated USD cost based on per-model pricing.

---

### `tag` — Tag a job

```bash
draftgraph tag JOB_ID TAG [TAG ...]
```

```bash
draftgraph tag 8be8678c seo client-abc published
```

Tags are additive — existing tags are kept.

---

### `delete` — Delete a job

```bash
draftgraph delete JOB_ID [--files]
```

Without `--files`, removes the job from the database only (project files stay on disk).
With `--files`, also deletes the entire project directory.

---

### `validate` — Check API keys & model IDs

```bash
draftgraph validate
```

Sends a minimal test request for each configured role and reports pass/fail, with the provider's reason for any failure (bad key, unknown model, no credits). Run this after changing `config/default.yaml` or your `.env` file.

---

## Pipeline Stages

A full run goes through these stages in order. Each stage's result is checkpointed to `state.json` so the job can be resumed if interrupted.

| # | Stage | What happens | Human gate? |
|---|-------|-------------|-------------|
| 1 | **Query Planning** | Generates web search queries from your topic | — |
| 2 | **Query Review** | You review, add, or remove queries | ✅ |
| 3 | **Research** | 3 researchers search the web and synthesise notes in parallel | — |
| 4 | **Research Merge** | Combines all synthesis notes into one document | — |
| 5 | **Planning** | Proposes 3 editorial angles with tone/audience | — |
| 6 | **Angle Approval** | You choose one angle | ✅ |
| 7 | **Build Plan** | Creates full outline with sections and word targets | — |
| 8 | **Writing + SEO** | Writers draft all sections; SEO analysis runs in parallel | — |
| 9 | **Review** | 3 supervisors score every section (0–10) | — |
| 10 | **Revision** | Failing sections are rewritten with supervisor feedback | — |
| ↺ | *(rounds 9–10 repeat up to `max_revisions` times)* | | |
| 11 | **Harmonization** | Single pass to unify tone across all sections | — |
| 12 | **Image Planning** | Agent reads article, proposes image prompts | — |
| 13 | **Image Approval** | You review/edit prompts, approve, or regenerate | ✅ (if images requested) |
| 14 | **Image Generation** | Google Imagen generates approved images | — |
| 15 | **Export** | Writes `final/article.md` and `final/metadata.json` | — |

---

## Image Approval UI

When images are requested, the pipeline pauses and shows a table of proposed prompts:

```
  #  Type     Title                     Placement           Ratio
  ──────────────────────────────────────────────────────────────
  1  main     Hero Image — …            Article header      16:9
  2  content  The Early Bond            After: Origins      4:3
  3  content  Modern Companion          After: Today        4:3
```

| Command | Action |
|---------|--------|
| `a` | Approve all enabled images and generate |
| `1 3` | Toggle image(s) on/off (space-separated numbers) |
| `s 2` | Show the full prompt for image #2 |
| `e 2` | Edit the prompt for image #2 |
| `r` | Discard all ideas and regenerate from the article |
| `q` | Skip image generation entirely |

---

## Project Output Structure

Every job writes its output to `projects/<timestamp>_<slug>/`:

```
projects/20260403_180633_why_cats_are.../
├── state.json                  ← full pipeline checkpoint (used by resume)
├── plan/
│   ├── search_queries.json     ← approved search queries
│   ├── angles.json             ← 3 proposed angles
│   └── chosen_plan.json        ← chosen angle + section outline
├── research/
│   ├── cache/                  ← raw Tavily API responses
│   ├── merged.md               ← combined research notes
│   ├── anthropic_synthesis.md
│   ├── google_synthesis.md
│   └── openai_synthesis.md
├── drafts/
│   ├── competitive/            ← all per-writer drafts (competitive mode)
│   ├── v1/ v2/ v3/             ← section versions after each revision round
├── reviews/
│   ├── v1_supervisor_anthropic.json
│   ├── v1_supervisor_google.json
│   └── v1_supervisor_openai.json
├── seo/
│   └── seo_report.json
├── images/
│   ├── prompts.json            ← image prompts (approved)
│   ├── main.png                ← hero image (16:9)
│   ├── content_1.png           ← content image (4:3)
│   └── …
├── archive/                    ← old output moved here by --archive
│   └── 20260403_182500/
│       └── images/…
└── final/
    ├── article.md                  ← final article (no images)
    ├── article_with_images.md      ← article with embedded image links (if images generated)
    └── metadata.json               ← word count, avg score, SEO keywords
```

---

## Configuration (`config/default.yaml`)

### Writing strategy

| Strategy | Cost | Description |
|----------|------|-------------|
| `single` | Low | One writer drafts all sections |
| `round_robin` | Medium | Sections distributed across multiple writers |
| `competitive` | High | All writers draft every section; best is kept via judge or merge |

Change in `config/default.yaml`:
```yaml
writing:
  strategy: "single"   # or "round_robin" or "competitive"
```

### Review settings

```yaml
pipeline:
  max_revisions: 3                    # max review→revision loops
  supervisor_approval_threshold: 8.0  # min avg score to pass (out of 10)
  voting_strategy: "average"          # "average" | "unanimous" | "majority"
```

- **average** — section passes if mean score across supervisors ≥ threshold
- **unanimous** — all supervisors must vote "approve"
- **majority** — more than half must vote "approve"

### Swapping models

Any agent can be reassigned to a different provider/model:

```yaml
agents:
  tone_harmonizer:
    provider: anthropic
    model: claude-opus-4-6   # was gemini-2.5-pro
```

Run `draftgraph validate` after changes.

---

## Tips

- **Job IDs** — use the short 8-character ID shown in `draftgraph jobs` everywhere a `JOB_ID` is needed.
- **Ctrl+C** during a run saves the checkpoint and sets status to `paused`. Resume with `draftgraph resume <id>`.
- **Search cache** — Tavily results are cached per query set in `research/cache/`. Re-running with the same queries skips the API call.
- **Competitive mode** individual drafts are kept in `drafts/competitive/` — useful for seeing what each model produced before the judge picked a winner.
- **Cost control** — switch to `strategy: "single"` and reduce `max_revisions: 1` for cheap exploratory runs.
