from __future__ import annotations

from typing import TYPE_CHECKING

from arti_core.tasks.models import Task, TaskStatus, TaskType

if TYPE_CHECKING:
    from arti_core.state import PipelineState


def build_seed_graph(
    state: PipelineState,
    researchers: list[tuple[str, str, str]],
) -> list[Task]:
    """Build the static task graph that reproduces the 8-phase pipeline.

    `researchers` is a list of (role, provider_name, model) — model is used as
    the task's resource key so researchers sharing a model run serially
    (rate-limit safety on free tiers) while distinct models run in parallel.

    Phases already completed per the state's checkpoint guards are seeded as
    COMPLETED, which is what makes run/resume idempotent — same semantics as
    the old `if not state.<guard>` checks.
    """
    done_queries = state.queries_approved
    done_research = bool(state.merged_research)
    done_plan = state.plan is not None
    done_write = bool(state.assembled_draft)
    done_review = state.revision_complete
    done_harmonize = bool(state.final_article)

    # The three planning tasks need individual guards, not one shared `done_plan`.
    # A job that parks at the angle gate has proposed angles but no plan yet; with
    # a shared guard, resuming would re-run propose_angles — a wasted LLM call that
    # also overwrites `proposed_angles`, so the id the human picked may no longer
    # match any angle. Both fields below already existed; only the wiring was wrong.
    done_propose = bool(state.proposed_angles) or done_plan
    done_angle_gate = state.chosen_angle_id is not None or done_plan

    # Image tasks each get their own guard so a job parked at the approval gate
    # resumes without re-planning prompts. When no images are requested the tasks
    # still run and no-op in their handlers — pre-completing them here would let
    # export unblock before harmonize, since readiness only looks at direct
    # dependencies.
    done_plan_images = bool(state.image_prompts) or state.image_prompts_approved
    done_image_gate = state.image_prompts_approved
    done_generate_images = bool(state.generated_images)

    def status(done: bool) -> TaskStatus:
        return TaskStatus.COMPLETED if done else TaskStatus.PENDING

    tasks = [
        Task(
            id="plan_queries",
            type=TaskType.PLAN_QUERIES,
            status=status(done_queries),
        ),
        Task(
            id="query_gate",
            type=TaskType.QUERY_GATE,
            depends_on=["plan_queries"],
            status=status(done_queries),
        ),
        Task(
            id="search",
            type=TaskType.SEARCH,
            depends_on=["query_gate"],
            status=status(done_research),
        ),
    ]

    research_ids = []
    for role, provider_name, model in researchers:
        tid = f"research:{role}"
        research_ids.append(tid)
        tasks.append(
            Task(
                id=tid,
                type=TaskType.RESEARCH,
                payload={"role": role, "provider": provider_name},
                depends_on=["search"],
                critical=False,  # one researcher of three failing is survivable
                resource=model,
                status=status(done_research),
            )
        )

    tasks += [
        Task(
            id="merge_research",
            type=TaskType.MERGE_RESEARCH,
            depends_on=research_ids,
            status=status(done_research),
        ),
        Task(
            id="propose_angles",
            type=TaskType.PROPOSE_ANGLES,
            depends_on=["merge_research"],
            status=status(done_propose),
        ),
        Task(
            id="angle_gate",
            type=TaskType.ANGLE_GATE,
            depends_on=["propose_angles"],
            status=status(done_angle_gate),
        ),
        Task(
            id="build_plan",
            type=TaskType.BUILD_PLAN,
            depends_on=["angle_gate"],
            status=status(done_plan),
        ),
        Task(
            id="write_sections",
            type=TaskType.WRITE_SECTIONS,
            depends_on=["build_plan"],
            status=status(done_write),
        ),
        Task(
            id="seo",
            type=TaskType.SEO,
            depends_on=["build_plan"],
            critical=False,  # writing proceeds without an SEO report
            status=status(done_write),
        ),
        Task(
            id="review:r1",
            type=TaskType.REVIEW_ROUND,
            payload={"round": 1},
            depends_on=["write_sections", "seo"],
            status=status(done_review),
        ),
        Task(
            id="harmonize",
            type=TaskType.HARMONIZE,
            depends_on=["review:r1"],
            status=status(done_harmonize),
        ),
        Task(
            id="plan_images",
            type=TaskType.PLAN_IMAGES,
            depends_on=["harmonize"],
            status=status(done_plan_images),
        ),
        Task(
            id="image_gate",
            type=TaskType.IMAGE_GATE,
            payload={"round": 1},
            depends_on=["plan_images"],
            status=status(done_image_gate),
        ),
        Task(
            id="generate_images",
            type=TaskType.GENERATE_IMAGES,
            depends_on=["image_gate"],
            status=status(done_generate_images),
        ),
        Task(
            id="export",
            type=TaskType.EXPORT,
            # harmonize is listed explicitly so export can't start early when the
            # image tasks are pre-completed by a checkpoint but harmonize is not
            depends_on=["harmonize", "generate_images"],
        ),
    ]
    return tasks
