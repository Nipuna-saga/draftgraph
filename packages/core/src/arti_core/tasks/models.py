from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class TaskType(str, Enum):
    PLAN_QUERIES = "plan_queries"
    QUERY_GATE = "query_gate"  # human gate 1
    SEARCH = "search"
    RESEARCH = "research"
    RESEARCH_GAP = "research_gap"  # dynamic: targeted gap-fill research
    MERGE_RESEARCH = "merge_research"
    PROPOSE_ANGLES = "propose_angles"
    ANGLE_GATE = "angle_gate"  # human gate 2
    BUILD_PLAN = "build_plan"
    WRITE_SECTIONS = "write_sections"
    SEO = "seo"
    REVIEW_ROUND = "review_round"
    REVISE_SECTIONS = "revise_sections"
    HARMONIZE = "harmonize"
    # Image generation is three tasks rather than one so the approval gate can
    # park (see scheduler.TaskParked): a single IMAGES task would have to hold the
    # human's decision inside its own handler.
    PLAN_IMAGES = "plan_images"
    IMAGE_GATE = "image_gate"  # human gate 3
    GENERATE_IMAGES = "generate_images"
    EXPORT = "export"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Task(BaseModel):
    """One unit of pipeline work.

    Tasks form a dependency graph. Handlers may emit new tasks on completion,
    which is how dynamic behavior (revision rounds, gap-fill research) enters
    the graph. `blocks` lets an emitted task insert itself *before* an existing
    downstream task: the scheduler appends this task's id to each listed
    task's depends_on at emission time.
    """

    id: str
    type: TaskType
    payload: dict = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    blocks: list[str] = Field(default_factory=list)
    priority: int = 0

    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    max_attempts: int = 1  # provider-level retry already exists in call_with_retry

    # A failed critical task aborts the job; a failed non-critical task only
    # cancels nothing — dependents still run (e.g. one researcher of three).
    critical: bool = True

    # Tasks sharing a resource key run serially (e.g. same LLM model on a
    # rate-limited free tier). None = no constraint.
    resource: str | None = None

    # Emission provenance / budget accounting
    emitted_by: str | None = None
    depth: int = 0

    error: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    def is_terminal(self) -> bool:
        return self.status in (
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        )
