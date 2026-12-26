from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.state import ImagePrompt

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


_PLACEMENT_SYSTEM_PROMPT = """\
You are an editorial layout specialist. You will receive an article and a list \
of image IDs with their descriptions. Your job is to insert placeholder tags \
into the article at the best positions for each image.

Rules:
- Use exactly the tag format: <!-- IMAGE:id --> (e.g. <!-- IMAGE:main -->, <!-- IMAGE:content_1 -->)
- Place the main/hero image at the very top of the article, before any text
- Place content images BETWEEN paragraphs at natural visual break points
- NEVER place a tag in the middle of a paragraph or sentence
- Distribute images evenly throughout the article
- Choose positions where a visual pause enhances the reading experience
- Return ONLY the full article text with the tags inserted — no explanations, no preamble, no wrapping
"""


class ImagePlannerAgent(Agent):
    """Reads the final article and proposes comprehensive image generation prompts.

    Two-step process:
    1. Generate image prompts (JSON) — what to generate
    2. Place placeholder tags in the article — where to put them
    """

    def __init__(
        self,
        router: ModelRouter,
        prompts_dir: str,
        main_image: bool,
        content_images: int,
        image_style: str = "photorealistic",
    ):
        super().__init__("image_planner", router, prompts_dir)
        self._main_image = main_image
        self._content_images = content_images
        self._image_style = image_style

    async def run(self, state: PipelineState) -> PipelineState:
        article_title = state.plan.chosen_angle.title if state.plan else state.topic
        word_count = len(state.final_article.split())

        requested_parts = []
        if self._main_image:
            requested_parts.append(
                "1 main/hero image (aspect_ratio 16:9, placement: Article header)"
            )
        for i in range(1, self._content_images + 1):
            requested_parts.append(
                f"content image #{i} (aspect_ratio 4:3, distributed in article body)"
            )

        # ── Step 1: Generate image prompts (JSON) ──────────────────────────
        user_prompt = (
            f"Article title: {article_title}\n"
            f"Article word count: ~{word_count} words\n"
            f"Image style: {self._image_style}\n"
            f"Images to generate:\n"
            + "\n".join(f"  - {r}" for r in requested_parts)
            + f"\n\nArticle:\n\n{state.final_article}"
        )

        response = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.7,
            max_tokens=4096,
            json_mode=True,
        )

        data = self._parse_json_dict(response)
        state.image_prompts = [ImagePrompt(**p) for p in data["image_prompts"]]

        images_dir = Path(state.project_path) / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / "prompts.json").write_text(
            json.dumps([p.model_dump() for p in state.image_prompts], indent=2)
        )

        # ── Step 2: Place placeholder tags in the article ──────────────────
        image_list = "\n".join(
            f"  - {p.id}: {p.title} ({p.placement})" for p in state.image_prompts
        )
        placement_prompt = f"Images to place:\n{image_list}\n\nArticle:\n\n{state.final_article}"

        draft_with_tags = await self.provider.complete(
            system_prompt=_PLACEMENT_SYSTEM_PROMPT,
            user_prompt=placement_prompt,
            temperature=0.3,
            max_tokens=8192,
        )

        # Save the draft with placeholder tags
        draft_path = Path(state.project_path) / "images" / "article_with_placeholders.md"
        draft_path.write_text(draft_with_tags)
        state.article_with_placeholders = draft_with_tags

        return state
