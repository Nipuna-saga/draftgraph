"""AI-generated article topic suggestions for the New Article form.

A single one-shot LLM call — not a pipeline stage, no job/registry writes —
reusing the same config-resolution machinery orchestrator_factory uses so it
respects any admin-configured model_settings override for the
"topic_suggester" role (see config/default.yaml's agents block).
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

from arti_core.agents.base import Agent

from backend.orchestrator_factory import resolve_pipeline_config

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings

_SYSTEM_PROMPT = (
    "You suggest engaging, specific article topics for a general audience. "
    "Each topic must be concrete enough to write a focused ~1000-2000 word "
    "article about — not a broad subject area or a generic phrase."
)

# A fixed prompt at temperature alone isn't enough for real variety: LLMs
# have strong "attractor" completions for open-ended brainstorming (in
# practice, the same handful of trivia-style topics kept coming back call
# after call). Sampling a few domains server-side and asking for one topic
# per domain forces structural variety that temperature can't guarantee.
_DOMAINS = [
    "science",
    "history",
    "technology",
    "food & cooking",
    "psychology",
    "nature & animals",
    "space & astronomy",
    "sports",
    "art & design",
    "geography & travel",
    "business & economics",
    "health & medicine",
    "language & linguistics",
    "music",
    "architecture & engineering",
    "ancient civilizations",
    "everyday objects",
    "weird laws & regulations",
    "myths & folklore",
    "future tech & innovation",
]


async def suggest_topics(
    settings: Settings, registry: JobRegistry, hint: str | None, count: int = 5
) -> list[str]:
    """Returns up to `count` topic strings. Raises on a malformed/empty LLM
    response rather than silently returning fewer/fake topics — the caller
    (the API endpoint) is responsible for turning that into a clean error."""
    from arti_core.models.router import ModelRouter

    config = resolve_pipeline_config(settings.pipeline_config, await registry.list_model_settings())
    provider = ModelRouter(config).get_provider("topic_suggester")

    # Domain-forcing only applies to fresh brainstorming — a hint means the
    # caller is steering toward (or refining) something specific, and
    # spreading that across unrelated domains would fight the instruction.
    if hint:
        domain_line = ""
        hint_line = f"\n{hint}\n"
    else:
        # Variety in a prompt, not anything security-relevant.
        domains = random.sample(_DOMAINS, k=min(count, len(_DOMAINS)))  # nosec B311
        domain_line = (
            f", one inspired by each of these domains so the set doesn't "
            f"cluster around a single kind of fact: {', '.join(domains)}"
        )
        hint_line = ""
    user_prompt = (
        f"Suggest {count} distinct article topics{domain_line}.{hint_line}\n"
        f"Return a JSON array of exactly {count} short strings — topics only, "
        "no numbering, no extra commentary, no markdown."
    )
    raw = await provider.complete(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        temperature=0.9,
        json_mode=True,
    )
    data = Agent._parse_json(raw)
    # Handle both a bare array and a wrapped {"topics": [...]} — models don't
    # reliably follow "return a JSON array" and wrap it in an object instead
    # (same quirk PlannerAgent.propose_angles already works around).
    topics = data if isinstance(data, list) else data.get("topics", [])
    if not isinstance(topics, list) or not topics:
        raise ValueError(f"Expected a non-empty JSON array of topics, got: {data!r:.300}")
    return [str(t) for t in topics[:count]]
