from __future__ import annotations

from enum import Enum
from pathlib import Path

from pydantic import BaseModel

from arti_core.tasks.models import Task


class PipelineStatus(str, Enum):
    IDLE = "idle"
    RESEARCHING = "researching"
    MERGING_RESEARCH = "merging_research"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    WRITING = "writing"
    SEO_ANALYZING = "seo_analyzing"
    REVIEWING = "reviewing"
    REVISING = "revising"
    HARMONIZING = "harmonizing"
    GENERATING_IMAGE_PROMPTS = "generating_image_prompts"
    GENERATING_IMAGES = "generating_images"
    COMPLETE = "complete"
    ERROR = "error"


class ImagePrompt(BaseModel):
    id: str  # "main" | "content_1" | "content_2" etc.
    type: str  # "main" | "content"
    title: str
    prompt: str  # comprehensive generation prompt
    placement: str  # "Article header" | "After: <brief description>"
    aspect_ratio: str = "16:9"


class GeneratedImage(BaseModel):
    prompt_id: str
    file_name: str  # relative to project images/ dir
    aspect_ratio: str


class AngleOption(BaseModel):
    id: int
    title: str
    description: str
    target_audience: str
    tone: str


class SectionPlan(BaseModel):
    id: str  # e.g. "section_0_intro"
    title: str
    key_points: list[str]  # high-level guidance, not rigid
    estimated_words: int
    assigned_model: str | None = None  # override per-section if desired


class ArticlePlan(BaseModel):
    chosen_angle: AngleOption
    headline_options: list[str]
    sections: list[SectionPlan]
    voice_guide: str  # tone description for writers
    total_target_words: int


class SectionDraft(BaseModel):
    """A single draft of a section, produced by one writer (used in competitive mode)."""

    writer_role: str  # e.g. "section_writer_2"
    content: str
    score: float | None = None  # filled by judge in competitive mode


class SupervisorVerdict(BaseModel):
    supervisor_id: str
    section_id: str
    score: float  # 0-10
    verdict: str  # "approve" | "revise"
    feedback: str
    plan_adherence: bool  # did it cover planned points?


class PipelineState(BaseModel):
    # Job identity
    job_id: str | None = None  # set by registry on creation

    # Input
    topic: str
    preferences: dict  # word_count, style, etc.
    project_path: str

    # Status
    status: PipelineStatus = PipelineStatus.IDLE
    current_version: int = 0
    error: str | None = None

    # Query planning phase
    search_queries: list[str] = []  # approved queries used for Tavily search
    queries_approved: bool = False  # True after human review step

    # Research phase
    raw_research: dict[str, str] = {}  # provider_name → raw notes
    merged_research: str = ""

    # Planning phase
    proposed_angles: list[AngleOption] = []
    chosen_angle_id: int | None = None
    plan: ArticlePlan | None = None
    # Set by the angle gate when the human asks for a different set of angles
    # instead of picking one; read once by the re-emitted PROPOSE_ANGLES task
    # and cleared immediately after, so it never silently applies to an
    # unrelated later round.
    angle_feedback: str | None = None

    # Writing phase
    sections: dict[str, str] = {}  # section_id → content (current version)
    section_drafts: dict[str, list[SectionDraft]] = {}  # competitive mode: all drafts per section
    section_writer_assignments: dict[str, str] = {}  # section_id → writer role used
    assembled_draft: str = ""

    # SEO phase
    seo_report: dict = {}

    # Review phase
    supervisor_verdicts: list[SupervisorVerdict] = []
    sections_to_revise: list[str] = []
    revision_history: list[dict] = []  # log of what changed each round
    revision_complete: bool = False  # True after review+revision loop finishes

    # Final
    final_article: str = ""
    metadata: dict = {}  # word count, scores, sources, SEO tags

    # Image generation phase
    image_prompts: list[ImagePrompt] = []
    image_prompts_approved: bool = False
    generated_images: list[GeneratedImage] = []
    article_with_placeholders: str = ""  # article with <!-- IMAGE:id --> tags

    # Task graph snapshot (informational; the guards above stay authoritative
    # for resume until the task list takes over as source of truth)
    tasks: list[Task] = []

    def save_to(self, project_path: str) -> None:
        """Checkpoint state to disk. Called after each pipeline phase."""
        path = Path(project_path) / "state.json"
        path.write_text(self.model_dump_json(indent=2))

    @classmethod
    def load_from(cls, project_path: str) -> PipelineState:
        """Load state from a checkpointed project directory."""
        path = Path(project_path) / "state.json"
        return cls.model_validate_json(path.read_text())
