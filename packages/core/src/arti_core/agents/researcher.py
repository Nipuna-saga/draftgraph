from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.base import ResearchContext, SearchSource
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


# Source text per researcher call: ~30K tokens. Enough for the key passages of
# a full search (10 queries x 5 results) plus some of each page's own text.
_MAX_CONTENT_CHARS = 120_000

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _page_text(markdown: str) -> str:
    """Page markdown without images, link targets, or lines that are only links
    (menus and footers), which otherwise fill the start of most pages."""
    lines = []
    for line in _IMAGE.sub("", markdown).splitlines():
        if _LINK.search(line) and not re.search(r"\w", _LINK.sub("", line)):
            continue
        lines.append(_LINK.sub(r"\1", line).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _source_text(source: SearchSource) -> str:
    """The search engine's key passages first, then the page itself, so that
    shortening a source loses its least relevant text."""
    page = _page_text(source.content) if source.content != source.snippet else ""
    return "\n\n".join(part for part in (source.snippet.strip(), page) if part)


def _fair_shares(lengths: list[int], budget: int) -> list[int]:
    """Split `budget` evenly, passing on what short items don't use."""
    shares = [0] * len(lengths)
    by_length = sorted(range(len(lengths)), key=lambda i: lengths[i])
    for position, i in enumerate(by_length):
        shares[i] = min(lengths[i], budget // (len(lengths) - position))
        budget -= shares[i]
    return shares


def format_sources(sources: list[SearchSource], max_chars: int = _MAX_CONTENT_CHARS) -> str:
    """Render every source within `max_chars` of source text. Cutting the
    joined text instead would let one long page push out all the others."""
    texts = [_source_text(s) for s in sources]
    shares = _fair_shares([len(t) for t in texts], max_chars)
    return "\n\n---\n\n".join(
        f"## {s.title}\nSource: {s.url}\n\n{text[:share]}"
        for s, text, share in zip(sources, texts, shares, strict=True)
    )


class ResearcherAgent(Agent):
    """Synthesizes Tavily-fetched content into structured research notes.

    All researcher instances receive the SAME source material. Diversity
    comes from each LLM's unique analytical perspective.
    """

    def __init__(
        self,
        role: str,  # e.g. "researcher_1"
        provider_name: str,  # key for state.raw_research (e.g. "anthropic")
        router: ModelRouter,
        prompts_dir: str,
        research_context: ResearchContext,
    ):
        super().__init__(role, router, prompts_dir, prompt_name="researcher")
        self.provider_name = provider_name
        self._research_context = research_context

    async def run(self, state: PipelineState) -> PipelineState:
        source_count = len(self._research_context.sources)
        content = format_sources(self._research_context.sources)

        user_prompt = (
            f"Topic: {state.topic}\n\n"
            f"Analyze the following {source_count} sources and produce "
            f"comprehensive, structured research notes:\n\n"
            f"{content}"
        )

        notes = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=16_000,  # headroom: the prompt asks for far less
        )

        state.raw_research[self.provider_name] = notes

        # Save to disk
        research_dir = Path(state.project_path) / "research"
        research_dir.mkdir(parents=True, exist_ok=True)
        (research_dir / f"{self.provider_name}_synthesis.md").write_text(notes)

        return state
