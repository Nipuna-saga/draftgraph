"""API response models.

Deliberately separate from the internal `arti_core.jobs.models` / `arti_core.tasks.models`
types rather than returning those directly:

- `Job.project_path` is a server filesystem path — infrastructure detail.
- `Job.config_snapshot` is the entire pipeline YAML; harmless today, but it
  becomes per-user configuration later, so it should never have been on the wire.

Keeping an explicit boundary means internal refactors can't silently change the
API contract.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field
from arti_core.jobs.gates import Gate, GateKind
from arti_core.jobs.models import (
    Job,
    ModelProfile,
    ModelSetting,
    Publication,
    PublicationStatus,
    StageRecord,
    User,
    UserRole,
)
from arti_core.tasks.models import Task

from backend.openrouter import OpenRouterModel
from backend.workers import WorkerJob, WorkerStatus


class JobSummary(BaseModel):
    """Row shape for the job list."""

    id: str
    short_id: str
    topic: str
    status: str
    created_at: datetime
    updated_at: datetime
    tags: list[str]
    total_tokens_used: int
    word_count: int | None = None
    style: str | None = None

    @classmethod
    def from_job(cls, job: Job) -> JobSummary:
        prefs = job.preferences or {}
        return cls(
            id=job.id,
            short_id=job.short_id,
            topic=job.topic,
            status=job.status.value,
            created_at=job.created_at,
            updated_at=job.updated_at,
            tags=job.tags,
            total_tokens_used=job.total_tokens_used,
            word_count=prefs.get("word_count"),
            style=prefs.get("style"),
        )


class JobDetail(JobSummary):
    """Job list row plus the fields only the detail view needs."""

    completed_at: datetime | None = None
    current_stage: str | None = None
    error: str | None = None
    revision_count: int
    total_api_calls: int
    final_score: float | None = None
    preferences: dict

    @classmethod
    def from_job(cls, job: Job) -> JobDetail:
        summary = JobSummary.from_job(job)
        return cls(
            **summary.model_dump(),
            completed_at=job.completed_at,
            current_stage=job.current_stage.value if job.current_stage else None,
            error=job.error,
            revision_count=job.revision_count,
            total_api_calls=job.total_api_calls,
            final_score=job.final_score,
            preferences=job.preferences or {},
        )


class StageOut(BaseModel):
    """One row of the job's execution audit trail."""

    id: str
    stage_type: str
    stage_label: str
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = None
    agent_role: str | None = None
    model_used: str | None = None
    tokens_used: int
    error: str | None = None
    # Relative to the job folder (e.g. "research/merged.md") — what
    # GET /jobs/{id}/artifact?path=... serves. None for stages that don't
    # write a standalone file (most human-gate stages).
    output_path: str | None = None

    @classmethod
    def from_stage(cls, stage: StageRecord) -> StageOut:
        return cls(
            id=stage.id,
            stage_type=stage.stage_type.value,
            stage_label=stage.stage_label,
            status=stage.status.value,
            started_at=stage.started_at,
            completed_at=stage.completed_at,
            duration_seconds=stage.duration_seconds,
            agent_role=stage.agent_role,
            model_used=stage.model_used,
            tokens_used=stage.tokens_used,
            error=stage.error,
            output_path=stage.output_path,
        )


class TaskOut(BaseModel):
    """One node of the scheduler's task graph, for the UI's task-tree view."""

    id: str
    type: str
    status: str
    depends_on: list[str]
    critical: bool
    attempts: int
    error: str | None = None
    emitted_by: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @classmethod
    def from_task(cls, task: Task) -> TaskOut:
        return cls(
            id=task.id,
            type=task.type.value,
            status=task.status.value,
            depends_on=task.depends_on,
            critical=task.critical,
            attempts=task.attempts,
            error=task.error,
            emitted_by=task.emitted_by,
            started_at=task.started_at,
            completed_at=task.completed_at,
        )


class ModelCost(BaseModel):
    """Usage and spend for one (provider, model) pair, summed across sessions."""

    provider: str
    model: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ImageCost(BaseModel):
    model: str = ""
    generated: int = 0
    failed: int = 0
    cost_usd: float = 0.0


class CostOut(BaseModel):
    """Cost breakdown read from the job's `usage.json`.

    Deliberately NOT sourced from `registry.get_cost_estimate()`: that reads
    `stages.model_used` / `stages.tokens_used`, which the pipeline never
    populates (every one of the 2.5k stage rows in the local DB has NULL/0), so
    it reports $0 for every job. `usage.json` is written by
    `Orchestrator._save_session_usage` from real provider counters and has the
    exact input/output split. See productionization_plan.md — populating the
    stages columns is the better long-term fix, best done alongside the Phase 1
    DB rework.
    """

    per_model: list[ModelCost]
    images: ImageCost
    sessions: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float


class GateOut(BaseModel):
    """A human decision point: what the pipeline is asking, and its payload
    (proposed queries, angles, or image prompts) for the UI to render."""

    id: str
    kind: str
    status: str
    payload: dict
    answer: dict | None = None
    created_at: datetime
    resolved_at: datetime | None = None

    @classmethod
    def from_gate(cls, gate: Gate) -> GateOut:
        return cls(
            id=gate.id,
            kind=gate.kind.value,
            status=gate.status.value,
            payload=gate.payload,
            answer=gate.answer,
            created_at=gate.created_at,
            resolved_at=gate.resolved_at,
        )


class GateAnswer(BaseModel):
    """The human's answer, one shape per gate kind (see backend/gates.py).

    Validated against the *pending gate's* kind rather than by which fields are
    set, so a stray field can't silently answer the wrong question.
    """

    queries: list[str] | None = None
    angle_id: int | None = None
    action: Literal["approve", "skip", "regenerate"] | None = None
    prompts: list[dict] | None = None
    # Only meaningful with action="regenerate" on an angle gate — steering text
    # for the next round of proposals (e.g. "focus on cost of living, not AI").
    hint: str | None = Field(default=None, max_length=500)

    def validate_for(self, kind: GateKind) -> str | None:
        """A human-readable problem, or None if the answer fits the gate."""
        if kind is GateKind.QUERY:
            if not self.queries:
                return "A query gate needs a non-empty 'queries' list"
        elif kind is GateKind.ANGLE:
            if self.action == "regenerate":
                pass
            elif self.angle_id is None:
                return "An angle gate needs 'angle_id', or action: regenerate"
        elif kind is GateKind.IMAGE:
            if self.action is None:
                return "An image gate needs 'action': approve, skip, or regenerate"
        return None


# Suggested writing styles, offered by the web form (GET /api/styles) and
# Slack's /write form. The pipeline has no fixed style enum — the style goes
# straight into the planner prompts as free text ("Desired style: {style}"),
# so these are suggestions, not a constraint: both forms also take a custom
# style. The CLI's own list (informative/conversational/technical/
# storytelling/persuasive) plus a few narrator voices.
STYLE_PRESETS: list[tuple[str, str]] = [
    ("Informative", "informative"),
    ("Conversational", "conversational"),
    ("Technical", "technical"),
    ("Storytelling", "storytelling"),
    ("Persuasive", "persuasive"),
    ("Sherlock Holmes narration", "Sherlock Holmes deductive narration"),
    ("Holmes & Watson dialogue", "Holmes and Watson dialogue"),
    ("Documentary narrator", "nature documentary narrator"),
    ("Noir detective monologue", "noir detective monologue"),
]


class StyleOut(BaseModel):
    label: str
    value: str


class JobCreate(BaseModel):
    """POST /jobs body — mirrors the CLI's `run` options."""

    topic: str = Field(min_length=3, max_length=500)
    word_count: int = Field(default=1200, ge=100, le=10_000)
    # No fixed enum on purpose — the pipeline injects this straight into the
    # planner/query-planner prompts as free text ("Desired style: {style}"),
    # so anything from a one-word preset to "sherlock holmes book" works. The
    # SPA offers a curated list plus a custom option; 100 chars covers both
    # comfortably without inviting prompt-sized essays here.
    style: str = Field(default="informative", max_length=100)
    main_image: bool = False
    content_images: int = Field(default=0, ge=0, le=10)
    image_style: str = Field(default="photorealistic", max_length=50)

    # "Advanced settings" on the New Article form — None means "use
    # config/default.yaml's static assignment", not "use this enum's first
    # value", so these stay optional rather than defaulting to a literal.
    # backend/orchestrator_factory.py's apply_job_overrides reads whichever
    # of these actually landed in preferences.
    writing_strategy: Literal["single", "round_robin", "competitive"] | None = None
    voting_strategy: Literal["average", "unanimous", "majority"] | None = None
    supervisor_approval_threshold: float | None = Field(default=None, ge=0, le=10)

    def to_preferences(self) -> dict:
        """The preferences dict the pipeline expects — image keys only present
        when images were requested, matching what the CLI writes. Advanced
        settings keys are only present when explicitly set, same reasoning."""
        prefs: dict = {"word_count": self.word_count, "style": self.style}
        if self.main_image:
            prefs["main_image"] = True
        if self.content_images > 0:
            prefs["content_images"] = self.content_images
        if self.main_image or self.content_images > 0:
            prefs["image_style"] = self.image_style
        if self.writing_strategy is not None:
            prefs["writing_strategy"] = self.writing_strategy
        if self.voting_strategy is not None:
            prefs["voting_strategy"] = self.voting_strategy
        if self.supervisor_approval_threshold is not None:
            prefs["supervisor_approval_threshold"] = self.supervisor_approval_threshold
        return prefs


class ArticleOut(BaseModel):
    """The exported article. Image references inside the markdown are relative
    (`../images/x.png`); the SPA rewrites them to /jobs/{id}/images/x.png."""

    markdown: str
    has_images: bool


class StatsOut(BaseModel):
    """Totals across every job — sum of finished usage.json spend plus the
    currently running job's live counters, so it matches what /jobs/{id}/cost
    would report once that job finishes."""

    total_cost_usd: float
    total_input_tokens: int
    total_output_tokens: int
    job_count: int


class BudgetOut(BaseModel):
    """None fields mean "no ceiling configured" (AGENTIC_BUDGET_USD unset)."""

    allocated_usd: float | None
    spent_usd: float
    remaining_usd: float | None


class RevisionRound(BaseModel):
    """One entry of state.revision_history — what got revised and why,
    for the "why did this section get revised" question a reader of the
    task graph can't answer from a status dot alone."""

    round: int
    revised_sections: list[str]
    avg_scores: dict[str, float]


class SupervisorVerdictOut(BaseModel):
    """One supervisor's vote on one section, mirroring arti_core.state.SupervisorVerdict."""

    supervisor_id: str
    section_id: str
    score: float
    verdict: str
    feedback: str
    plan_adherence: bool


class ReviewOut(BaseModel):
    """Reviewer voting and revision history, read from the job's checkpoint —
    the "why" behind the task graph's review_round/revise_sections nodes."""

    verdicts: list[SupervisorVerdictOut]
    revision_history: list[RevisionRound]


class ArtifactOut(BaseModel):
    """Raw content of one file inside a job's project folder."""

    path: str
    content: str


class UserOut(BaseModel):
    """A user account — never includes password_hash."""

    id: str
    email: str
    role: UserRole
    created_at: datetime

    @classmethod
    def from_user(cls, user: User) -> UserOut:
        return cls(id=user.id, email=user.email, role=user.role, created_at=user.created_at)


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateUserRequest(BaseModel):
    email: str
    password: str = Field(min_length=8)
    role: UserRole = UserRole.USER


class ModelSettingOut(BaseModel):
    """A pipeline role's provider/model assignment — either an admin override
    (from the model_settings table) or config/default.yaml's static default,
    already merged by whichever registry/config call built this."""

    role: str
    provider: str
    model: str
    updated_at: datetime | None = None  # None for a role with no admin override yet

    @classmethod
    def from_setting(cls, setting: ModelSetting) -> ModelSettingOut:
        return cls(
            role=setting.role,
            provider=setting.provider,
            model=setting.model,
            updated_at=setting.updated_at,
        )


class UpdateModelSettingRequest(BaseModel):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)


class ModelAssignment(BaseModel):
    provider: str
    model: str


class ModelProfileOut(BaseModel):
    """A saved, named snapshot of every role's provider/model assignment —
    see arti_core/jobs/models.py's ModelProfile."""

    id: str
    name: str
    assignments: dict[str, ModelAssignment]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_profile(cls, profile: ModelProfile) -> ModelProfileOut:
        return cls(
            id=profile.id,
            name=profile.name,
            assignments={role: ModelAssignment(**a) for role, a in profile.assignments.items()},
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )


class CreateModelProfileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class OpenRouterModelOut(BaseModel):
    """One entry from OpenRouter's public model catalog — a flat pass-through
    shape, not tied to any internal model, matching ModelCost/ImageCost's
    style for external-data DTOs."""

    id: str
    name: str
    prompt_price: float
    completion_price: float
    context_length: int | None

    @classmethod
    def from_catalog_entry(cls, entry: OpenRouterModel) -> OpenRouterModelOut:
        return cls(
            id=entry.id,
            name=entry.name,
            prompt_price=entry.prompt_price,
            completion_price=entry.completion_price,
            context_length=entry.context_length,
        )


class ModelUsageHistoryOut(BaseModel):
    """Historical average input/output tokens per call for this role,
    across every completed stage it has ever run (arti_core.jobs.registry's
    get_role_usage_stats) — genuinely per-role, backed by
    stages.agent_role/input_tokens/output_tokens.
    sample_calls=0 means no history yet, not a $0.00 estimate."""

    provider: str
    model: str
    avg_input_tokens: float
    avg_output_tokens: float
    sample_calls: int


class JobCostEstimateOut(BaseModel):
    """Average actual cost/tokens from the current user's own completed
    articles — see backend/costs.py::estimate_new_job_cost for why this
    isn't a per-word formula. Always scoped to the requesting user, even for
    an admin ("what will *my* article cost", not a deployment-wide figure)."""

    avg_cost_usd: float
    avg_input_tokens: float
    avg_output_tokens: float
    sample_size: int
    matched_by_word_count: bool


class SuggestTopicsRequest(BaseModel):
    # Free text steering ("focus on cost of living, not AI") — same idea as
    # the angle-regenerate hint on GateAnswer.
    hint: str | None = Field(default=None, max_length=500)
    count: int = Field(default=5, ge=1, le=10)


class SuggestTopicsOut(BaseModel):
    topics: list[str]


class WorkerJobOut(BaseModel):
    """High-level "which part of which job, for whom" — not logs. Sourced
    from the job's own stages table (current_stage's real live signal, see
    backend/workers.py) rather than the (never-populated) Job.current_stage
    column."""

    id: str
    short_id: str
    topic: str
    status: str
    current_stage: str | None
    owner_email: str | None

    @classmethod
    def from_worker_job(cls, job: WorkerJob) -> WorkerJobOut:
        return cls(
            id=job.id,
            short_id=job.short_id,
            topic=job.topic,
            status=job.status,
            current_stage=job.current_stage,
            owner_email=job.owner_email,
        )


class WorkerStatusOut(BaseModel):
    """One procrastinate worker process — idle, or the job it's running."""

    worker_id: int
    last_heartbeat: datetime
    alive: bool
    current_job: WorkerJobOut | None

    @classmethod
    def from_status(cls, status: WorkerStatus) -> WorkerStatusOut:
        return cls(
            worker_id=status.worker_id,
            last_heartbeat=status.last_heartbeat,
            alive=status.alive,
            current_job=WorkerJobOut.from_worker_job(status.current_job)
            if status.current_job
            else None,
        )


class PublicationOut(BaseModel):
    """Where a job's article is on its way to the site. `warnings` is only
    populated on the response that opened the PR — they're validation notes
    about the rendered article, also written into the PR description."""

    status: PublicationStatus
    slug: str
    pr_number: int
    pr_url: str
    preview_url: str | None
    live_url: str | None
    created_at: datetime
    merged_at: datetime | None
    warnings: list[str] = []

    @classmethod
    def from_publication(
        cls, pub: Publication, warnings: list[str] | None = None
    ) -> PublicationOut:
        return cls(
            status=pub.status,
            slug=pub.slug,
            pr_number=pub.pr_number,
            pr_url=pub.pr_url,
            preview_url=pub.preview_url,
            live_url=pub.live_url,
            created_at=pub.created_at,
            merged_at=pub.merged_at,
            warnings=warnings or [],
        )
