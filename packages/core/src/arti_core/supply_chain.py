"""Supply-chain publisher: converts a completed job folder into a publish-ready MDX file.

Usage (via CLI):
    python -m arti_cli.main publish <job-id>
    python -m arti_cli.main publish <job-id> --output-dir /path/to/blog-site
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.agents.base import Agent

if TYPE_CHECKING:
    from arti_core.models.base import LLMProvider

logger = logging.getLogger(__name__)

# The site's frontmatter limits (docs/supply-chain-rules.md §6). Titles are
# picked to fit them, and validation enforces them.
TITLE_MAX = 70
SEO_TITLE_MAX = 60


# Markdown that MDX parses differently from plain markdown, outside code:
# HTML comments (the pipeline's own <!-- section:... --> markers), autolinks
# (<https://...>), and any other `<`, `{` or `}` — MDX reads those as the
# start of JSX or a JS expression, so the site's build fails on them.
_FENCE = re.compile(r"^(```|~~~)")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
_AUTOLINK = re.compile(r"<(https?://[^\s>]+)>")


def _mdx_safe(text: str) -> str:
    """Make markdown compile as MDX without changing what it renders as:
    drop HTML comments, turn autolinks into [url](url), and backslash-escape
    `<`, `{` and `}` in prose. Fenced code blocks and inline code are left
    exactly as they are — MDX treats their contents as literal already."""
    out: list[str] = []
    prose: list[str] = []
    in_fence = False

    def flush() -> None:
        if prose:
            out.append(_mdx_safe_prose("\n".join(prose)))
            prose.clear()

    for line in text.split("\n"):
        if _FENCE.match(line.lstrip()):
            if not in_fence:
                flush()
            in_fence = not in_fence
            out.append(line)
        elif in_fence:
            out.append(line)
        else:
            prose.append(line)
    flush()
    return "\n".join(out)


def _mdx_safe_prose(text: str) -> str:
    text = _HTML_COMMENT.sub("", text)
    text = _AUTOLINK.sub(r"[\1](\1)", text)
    parts: list[str] = []
    last = 0
    for code in _INLINE_CODE.finditer(text):
        parts.append(_escape_mdx(text[last : code.start()]))
        parts.append(code.group(0))
        last = code.end()
    parts.append(_escape_mdx(text[last:]))
    return "".join(parts)


def _escape_mdx(text: str) -> str:
    # Not already escaped: a preceding backslash means the author meant it.
    return re.sub(r"(?<!\\)([<{}])", r"\\\1", text)


def _shorten(text: str, limit: int) -> str:
    """Cut `text` to at most `limit` chars at a word boundary, dropping any
    trailing punctuation the cut leaves dangling ("Why X: The" not "Why X:")."""
    if len(text) <= limit:
        return text
    cut = text[: limit + 1].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    return cut.rstrip(" ,;:—–-") or text[:limit]


# Fixed tag vocabulary — LLM picks from this list, never invents new ones.
TAG_VOCABULARY = [
    "science",
    "technology",
    "history",
    "culture",
    "nature",
    "psychology",
    "health",
    "engineering",
    "philosophy",
    "economics",
    "politics",
    "space",
    "ai",
    "environment",
    "creativity",
    "sports",
    "music",
    "art",
    "food",
    "travel",
    "education",
    "business",
    "design",
    "society",
    "entertainment",
    "photography",
    "architecture",
    "literature",
    "mathematics",
    "biology",
    "general",
    "kids",
]


@dataclass
class RenderedArticle:
    """An article rendered for the site, held in memory rather than written anywhere.

    The shared core of both publish paths: the CLI writes it to a local site
    checkout (SupplyChainPublisher.publish), the web app commits it to the
    site's GitHub repo instead — neither needs to re-derive slug/frontmatter.
    Paths in `files()` are relative to the site repo root, matching the
    layout `publish(output_dir=...)` writes.
    """

    slug: str
    title: str
    mdx: str
    images: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    validation_errors: list[str] = field(default_factory=list)

    @property
    def mdx_relpath(self) -> str:
        return f"content/articles/{self.slug}.mdx"

    def image_relpath(self, image: Path) -> str:
        return f"public/images/articles/{self.slug}/{image.name}"


@dataclass
class PublishResult:
    """Return value from SupplyChainPublisher.publish()."""

    mdx_path: Path
    images_dir: Path | None
    slug: str
    warnings: list[str] = field(default_factory=list)
    validation_errors: list[str] = field(default_factory=list)


class SupplyChainPublisher:
    """Deterministic transformer: job folder → MDX + images."""

    async def publish(
        self,
        project_path: str,
        output_dir: str | None = None,
        provider: LLMProvider | None = None,
    ) -> PublishResult:
        root = Path(project_path)

        # ── Existing tags (only when writing to a site directory) ────────
        existing_tags: set[str] = set()
        existing_slugs: set[str] = set()
        if output_dir:
            existing_tags, existing_slugs = self._scan_existing_articles(Path(output_dir))

        rendered = await self.render(
            project_path,
            existing_slugs=existing_slugs,
            existing_tags=existing_tags,
            provider=provider,
        )

        # ── Determine output paths ───────────────────────────────────────
        if output_dir:
            mdx_path = Path(output_dir) / rendered.mdx_relpath
            images_dest = Path(output_dir) / "public" / "images" / "articles" / rendered.slug
        else:
            mdx_path = root / "publish" / f"{rendered.slug}.mdx"
            images_dest = root / "publish" / "images" / rendered.slug

        # ── Write MDX ────────────────────────────────────────────────────
        mdx_path.parent.mkdir(parents=True, exist_ok=True)
        mdx_path.write_text(rendered.mdx)

        # ── Copy images ──────────────────────────────────────────────────
        copied = self._copy_images(root / "images", images_dest)

        return PublishResult(
            mdx_path=mdx_path,
            images_dir=images_dest if copied else None,
            slug=rendered.slug,
            warnings=rendered.warnings,
            validation_errors=rendered.validation_errors,
        )

    async def render(
        self,
        project_path: str,
        *,
        existing_slugs: set[str] | None = None,
        existing_tags: set[str] | None = None,
        provider: LLMProvider | None = None,
    ) -> RenderedArticle:
        """Build the MDX and image list for a job folder without writing anything.

        `existing_slugs`/`existing_tags` describe the target site, however the
        caller learned them (a local checkout scan, or the GitHub tree) — an
        existing slug is a validation error, since publishing would overwrite
        that article.
        """
        root = Path(project_path)
        existing_slugs = existing_slugs or set()
        existing_tags = existing_tags or set()

        # ── Load all source data ─────────────────────────────────────────
        plan = self._load_json(root / "plan" / "chosen_plan.json")
        seo = self._normalize_seo(self._load_json(root / "seo" / "seo_report.json"))
        state = self._load_json(root / "state.json")
        article_text = self._load_article(root)

        # ── Slug ─────────────────────────────────────────────────────────
        seo_title = self._deep_get(seo, "title_tag.suggested", "")
        title = self._resolve_title(plan, seo_title)
        slug = self._generate_slug(seo_title or title)
        seo_title_val = self._resolve_seo_title(plan, seo_title, title)

        # ── Frontmatter fields ───────────────────────────────────────────
        subtitle = self._first_sentence(
            self._deep_get(plan, "chosen_angle.description", ""), max_len=120
        )
        today = date.today().isoformat()
        tags = await self._derive_tags(seo, plan, provider)
        keywords = self._assemble_keywords(seo)
        excerpt = self._deep_get(seo, "meta_description.suggested", "")
        seo_desc = excerpt or self._first_sentence(article_text, max_len=155)
        if not excerpt:
            excerpt = seo_desc
        style = self._resolve_style(state, plan)
        reading_time = math.ceil(len(article_text.split()) / 230) or 1
        og_image = "/images/og-default.png"

        frontmatter = {
            "title": title,
            "subtitle": subtitle,
            "date": today,
            "tags": tags,
            "style": style,
            "excerpt": excerpt,
            "seoTitle": seo_title_val,
            "seoDescription": seo_desc,
            "keywords": keywords,
            "readingTime": reading_time,
            "ogImage": og_image,
        }
        # Drop empty optional fields
        if not subtitle:
            frontmatter.pop("subtitle", None)
        if not style:
            frontmatter.pop("style", None)

        # ── Process article body ─────────────────────────────────────────
        body = self._process_body(article_text, slug)

        # ── Validate ─────────────────────────────────────────────────────
        errors = self._validate(frontmatter, body, slug, existing_slugs)
        warnings = self._collect_warnings(frontmatter, body, seo, tags, existing_tags, root)

        return RenderedArticle(
            slug=slug,
            title=title,
            mdx=self._render_mdx(frontmatter, body),
            images=self._image_files(root / "images"),
            warnings=warnings,
            validation_errors=errors,
        )

    # ── Data loading ─────────────────────────────────────────────────────

    @staticmethod
    def _load_json(path: Path) -> dict:
        if not path.exists():
            return {}
        return json.loads(path.read_text())

    @staticmethod
    def _normalize_seo(raw: dict) -> dict:
        """Handle multiple SEO report shapes.

        The SEO agent sometimes nests everything under 'seo_analysis',
        and keywords may be plain strings instead of {keyword: "..."} objects.
        Normalize to the canonical flat format the publisher expects.
        """
        # Unwrap top-level wrapper if present
        seo = raw.get("seo_analysis", raw)

        # Promote nested keywords to top level
        kw_block = seo.get("keywords", {})
        if kw_block and "primary_keyword" not in seo:
            primary = kw_block.get("primary_keyword", "")
            secondary = kw_block.get("secondary_keywords", [])
            # Normalize primary to dict form
            if isinstance(primary, str):
                seo["primary_keyword"] = {"keyword": primary}
            elif isinstance(primary, dict):
                seo["primary_keyword"] = primary
            # Normalize secondary to list-of-dict form
            normalized = []
            for item in secondary:
                if isinstance(item, str):
                    normalized.append({"keyword": item})
                elif isinstance(item, dict):
                    normalized.append(item)
            seo["secondary_keywords"] = normalized

        # Also handle top-level primary_keyword as plain string
        if isinstance(seo.get("primary_keyword"), str):
            seo["primary_keyword"] = {"keyword": seo["primary_keyword"]}

        # Handle top-level secondary_keywords as plain strings
        if seo.get("secondary_keywords"):
            normalized = []
            for item in seo["secondary_keywords"]:
                if isinstance(item, str):
                    normalized.append({"keyword": item})
                elif isinstance(item, dict):
                    normalized.append(item)
            seo["secondary_keywords"] = normalized

        # Normalize title_tag / meta_description shapes
        # Some reports use "suggested_title_tag" instead of "title_tag.suggested"
        if "title_tag" not in seo and "suggested_title_tag" in seo:
            seo["title_tag"] = {"suggested": seo["suggested_title_tag"]}
        if "meta_description" not in seo and "suggested_meta_description" in seo:
            seo["meta_description"] = {"suggested": seo["suggested_meta_description"]}
        # ...and some give the suggestion itself as a plain string
        for key in ("title_tag", "meta_description"):
            if isinstance(seo.get(key), str):
                seo[key] = {"suggested": seo[key]}

        return seo

    @staticmethod
    def _load_article(root: Path) -> str:
        """article_with_images.md if exists, else article.md."""
        with_images = root / "final" / "article_with_images.md"
        if with_images.exists():
            return with_images.read_text()
        plain = root / "final" / "article.md"
        if plain.exists():
            return plain.read_text()
        raise FileNotFoundError(
            f"No article found in {root / 'final'}. Expected article_with_images.md or article.md"
        )

    # ── Slug generation (rules 2.1) ─────────────────────────────────────

    @staticmethod
    def _generate_slug(title: str) -> str:
        slug = title.lower()
        slug = slug.replace(" ", "-")
        slug = re.sub(r"[^a-z0-9-]", "", slug)
        slug = re.sub(r"-{2,}", "-", slug)
        slug = slug.strip("-")
        if len(slug) > 60:
            truncated = slug[:60]
            last_hyphen = truncated.rfind("-")
            if last_hyphen > 20:
                slug = truncated[:last_hyphen]
            else:
                slug = truncated
        return slug

    # ── Title resolution ─────────────────────────────────────────────────

    @staticmethod
    def _title_candidates(plan: dict, seo_title: str) -> list[str]:
        """Every title the pipeline proposed, in order of preference."""
        candidates = [str(h) for h in plan.get("headline_options", []) if h]
        angle_title = plan.get("chosen_angle", {}).get("title")
        if angle_title:
            candidates.append(str(angle_title))
        if seo_title:
            candidates.append(seo_title)
        return candidates

    @classmethod
    def _resolve_title(cls, plan: dict, seo_title: str) -> str:
        """The first proposed title within the site's limit (rules 6) — the
        planner offers several headlines, and the first is often the long,
        punchy one — else the first one shortened to fit."""
        candidates = cls._title_candidates(plan, seo_title)
        if not candidates:
            return "Untitled Article"
        return next((c for c in candidates if len(c) <= TITLE_MAX), None) or _shorten(
            candidates[0], TITLE_MAX
        )

    @classmethod
    def _resolve_seo_title(cls, plan: dict, seo_title: str, title: str) -> str:
        """The SEO agent's suggestion if it fits the limit; else the first
        fitting candidate (the title first); else the title shortened."""
        candidates = [seo_title, title, *cls._title_candidates(plan, "")]
        return next((c for c in candidates if c and len(c) <= SEO_TITLE_MAX), None) or _shorten(
            seo_title or title, SEO_TITLE_MAX
        )

    # ── Style resolution ─────────────────────────────────────────────────

    @staticmethod
    def _resolve_style(state: dict, plan: dict) -> str:
        prefs = state.get("preferences", {})
        if prefs.get("style"):
            return prefs["style"]
        voice = plan.get("voice_guide", "")
        if voice:
            # Summarize to first 2-3 words
            words = voice.split()[:3]
            return " ".join(words)
        return ""

    # ── Tag derivation (rules 2.3) ───────────────────────────────────────

    @staticmethod
    async def _derive_tags(seo: dict, plan: dict, provider: LLMProvider | None) -> list[str]:
        """Use LLM to map SEO keywords → tags from TAG_VOCABULARY."""
        keywords = []
        primary = seo.get("primary_keyword", {})
        if isinstance(primary, dict) and primary.get("keyword"):
            keywords.append(primary["keyword"])
        for kw_obj in seo.get("secondary_keywords", []):
            kw = kw_obj.get("keyword", "") if isinstance(kw_obj, dict) else str(kw_obj)
            if kw:
                keywords.append(kw)

        title = plan.get("chosen_angle", {}).get("title", "")
        description = plan.get("chosen_angle", {}).get("description", "")
        audience = plan.get("chosen_angle", {}).get("target_audience", "")

        if not provider:
            return ["general"]

        tag_list = ", ".join(TAG_VOCABULARY)
        keyword_list = "\n".join(f"- {kw}" for kw in keywords)

        try:
            raw = await provider.complete(
                system_prompt=(
                    "You are a content tagger. Pick 2-5 tags from ONLY this list:\n"
                    f"[{tag_list}]\n\n"
                    "Return a JSON array of strings. Most relevant tag first. "
                    "Do NOT invent new tags — only use tags from the list above."
                ),
                user_prompt=(
                    f"Article title: {title}\n"
                    f"Angle: {description}\n"
                    f"Target audience: {audience}\n"
                    f"SEO keywords:\n{keyword_list or '(none)'}\n\n"
                    "Which tags best categorize this article?"
                ),
                temperature=0.2,
                max_tokens=100,
                json_mode=True,
            )

            # Models often fence their JSON (```json ... ```) or add a line
            # of prose — the agents' own parser copes with both.
            tags = Agent._parse_json(raw)
            if isinstance(tags, dict):
                tags = tags.get("tags", [])
            # Filter to only vocabulary tags, deduplicated, in order
            valid = list(dict.fromkeys(t for t in tags if t in TAG_VOCABULARY))
            if len(valid) == 1 and valid[0] != "general":
                # The site needs 2-5 tags; "general" is a real vocabulary tag
                # and the least wrong second one.
                valid.append("general")
            if len(valid) >= 2:
                return valid[:5]
            logger.warning("Tag mapping returned too few usable tags: %r", tags)
        except Exception as exc:
            # LLM unavailable (overloaded, no key, unparseable reply, ...)
            logger.warning(
                "Tag mapping via %s failed: %s",
                getattr(provider, "model", provider),
                exc,
            )

        return ["general"]

    # ── Keyword assembly (rules 2.4) ─────────────────────────────────────

    @staticmethod
    def _assemble_keywords(seo: dict) -> list[str]:
        keywords: list[str] = []
        primary = seo.get("primary_keyword", {})
        if isinstance(primary, dict) and primary.get("keyword"):
            keywords.append(primary["keyword"])
        elif isinstance(primary, str) and primary:
            keywords.append(primary)

        for kw_obj in seo.get("secondary_keywords", []):
            kw = kw_obj.get("keyword", "") if isinstance(kw_obj, dict) else str(kw_obj)
            if kw:
                keywords.append(kw)

        return keywords or ["general"]

    # ── Body processing (rules 4.2–4.5) ─────────────────────────────────

    @staticmethod
    def _process_body(text: str, slug: str) -> str:
        text = _mdx_safe(text)

        # 4.2 — Rewrite image paths
        text = re.sub(
            r"!\[([^\]]*)\]\(\.\./images/([^)]+)\)",
            rf"![\1](/images/articles/{slug}/\2)",
            text,
        )

        # 4.4 — Downgrade headings: # and ## → ###
        lines = text.split("\n")
        processed = []
        for line in lines:
            if re.match(r"^#{1,2}\s", line):
                # Count leading #s
                match = re.match(r"^(#{1,2})\s+(.*)", line)
                if match:
                    line = f"### {match.group(2)}"
            processed.append(line)

        return "\n".join(processed)

    # ── Image copying (rules 5) ──────────────────────────────────────────

    @staticmethod
    def _image_files(src_dir: Path) -> list[Path]:
        """The publishable images in a job's images/ folder — everything but the
        prompt log and placeholder draft that image generation leaves there."""
        if not src_dir.exists():
            return []
        return sorted(
            f
            for f in src_dir.iterdir()
            if f.is_file() and f.name != "prompts.json" and f.name != "article_with_placeholders.md"
        )

    @classmethod
    def _copy_images(cls, src_dir: Path, dest_dir: Path) -> bool:
        image_files = cls._image_files(src_dir)
        if not image_files:
            return False

        dest_dir.mkdir(parents=True, exist_ok=True)
        for f in image_files:
            shutil.copy2(f, dest_dir / f.name)
        return True

    # ── MDX rendering ────────────────────────────────────────────────────

    @staticmethod
    def _render_mdx(frontmatter: dict, body: str) -> str:
        """Render frontmatter as YAML + body into a single MDX string."""
        lines = ["---"]
        for key, value in frontmatter.items():
            if isinstance(value, list):
                items = ", ".join(f'"{v}"' for v in value)
                lines.append(f"{key}: [{items}]")
            elif isinstance(value, int):
                lines.append(f"{key}: {value}")
            elif isinstance(value, str):
                # Quote strings that contain special YAML chars
                if any(c in value for c in ":#[]{}|>&*!%@`"):
                    escaped = value.replace('"', '\\"')
                    lines.append(f'{key}: "{escaped}"')
                else:
                    lines.append(f'{key}: "{value}"')
            else:
                lines.append(f"{key}: {value}")
        lines.append("---")
        lines.append("")
        lines.append(body)
        return "\n".join(lines)

    # ── Validation (rules 6) ─────────────────────────────────────────────

    @staticmethod
    def _validate(fm: dict, body: str, slug: str, existing_slugs: set[str]) -> list[str]:
        errors: list[str] = []
        title = fm.get("title", "")
        if len(title) > TITLE_MAX:
            errors.append(f"title exceeds {TITLE_MAX} chars ({len(title)})")
        seo_title = fm.get("seoTitle", "")
        if len(seo_title) > SEO_TITLE_MAX:
            errors.append(f"seoTitle exceeds {SEO_TITLE_MAX} chars ({len(seo_title)})")
        seo_desc = fm.get("seoDescription", "")
        if len(seo_desc) > 155:
            errors.append(f"seoDescription exceeds 155 chars ({len(seo_desc)})")
        excerpt = fm.get("excerpt", "")
        if len(excerpt) > 200:
            errors.append(f"excerpt exceeds 200 chars ({len(excerpt)})")
        tags = fm.get("tags", [])
        if not (2 <= len(tags) <= 5):
            errors.append(f"tags count is {len(tags)} (expected 2-5)")
        keywords = fm.get("keywords", [])
        if len(keywords) < 2:
            errors.append(f"keywords count is {len(keywords)} (expected >= 2)")

        # Check for h1/h2 in body
        for line in body.split("\n"):
            if re.match(r"^#{1,2}\s", line):
                errors.append(f"h1/h2 heading found in body: {line[:60]}")
                break

        if slug in existing_slugs:
            errors.append(f"slug '{slug}' conflicts with existing article")

        return errors

    # ── Warnings (rules 7) ───────────────────────────────────────────────

    @staticmethod
    def _collect_warnings(
        fm: dict,
        body: str,
        seo: dict,
        tags: list[str],
        existing_tags: set[str],
        project_root: Path,
    ) -> list[str]:
        warnings: list[str] = []

        # Tags outside vocabulary (shouldn't happen but safety check)
        for tag in tags:
            if tag not in TAG_VOCABULARY:
                warnings.append(f"Tag '{tag}' is not in the standard vocabulary")
            elif existing_tags and tag not in existing_tags:
                warnings.append(f"Tag '{tag}' hasn't been used in any existing article yet")

        # Article length
        word_count = len(body.split())
        if word_count < 800:
            warnings.append(f"Article is short ({word_count} words, expected >= 800)")
        elif word_count > 4000:
            warnings.append(f"Article is long ({word_count} words, expected <= 4000)")

        # Missing SEO report
        if not seo:
            warnings.append("SEO report missing — frontmatter derived from chosen_plan.json")

        # Missing images referenced in body
        images_dir = project_root / "images"
        for match in re.finditer(r"!\[[^\]]*\]\([^)]*?/([^/)]+)\)", body):
            filename = match.group(1)
            if images_dir.exists() and not (images_dir / filename).exists():
                warnings.append(
                    f"Image '{filename}' referenced in article but missing from images/"
                )

        # seoTitle length warning (soft)
        seo_title = fm.get("seoTitle", "")
        if len(seo_title) > SEO_TITLE_MAX:
            warnings.append(f"seoTitle exceeds {SEO_TITLE_MAX} chars ({len(seo_title)})")

        return warnings

    # ── Scan existing articles ───────────────────────────────────────────

    @staticmethod
    def _scan_existing_articles(site_dir: Path) -> tuple[set[str], set[str]]:
        """Scan content/articles/*.mdx for existing tags and slugs."""
        tags: set[str] = set()
        slugs: set[str] = set()
        articles_dir = site_dir / "content" / "articles"
        if not articles_dir.exists():
            return tags, slugs

        for mdx_file in articles_dir.glob("*.mdx"):
            slugs.add(mdx_file.stem)
            text = mdx_file.read_text()
            # Extract tags from frontmatter
            fm_match = re.search(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
            if fm_match:
                fm_text = fm_match.group(1)
                tags_match = re.search(r"tags:\s*\[([^\]]*)\]", fm_text)
                if tags_match:
                    raw = tags_match.group(1)
                    for t in re.findall(r'"([^"]*)"', raw):
                        tags.add(t)
        return tags, slugs

    # ── Helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _deep_get(d: dict, dotted_key: str, default: str = "") -> str:
        """Nested dict access: 'title_tag.suggested' → d['title_tag']['suggested']."""
        keys = dotted_key.split(".")
        current: object = d
        for k in keys:
            if isinstance(current, dict):
                current = current.get(k)
            else:
                return default
            if current is None:
                return default
        return str(current) if current else default

    @staticmethod
    def _first_sentence(text: str, max_len: int = 120) -> str:
        """Extract the first prose sentence, skipping images/headings/blanks."""
        # Find the first real prose line
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            if line.startswith(("![", "#", "---", "<!--")):
                continue
            # Match up to the first sentence-ending punctuation
            match = re.match(r"^(.+?[.!?])\s", line)
            sentence = match.group(1) if match else line[:max_len]
            if len(sentence) > max_len:
                sentence = sentence[:max_len].rsplit(" ", 1)[0]
            return sentence.strip()
        return text[:max_len].strip()
