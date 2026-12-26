"""Tests for the supply-chain publisher: job folder -> MDX file.

See docs/supply-chain-rules.md for the field-by-field rulebook this
implements.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from arti_core.supply_chain import (
    TAG_VOCABULARY,
    PublishResult,
    RenderedArticle,
    SupplyChainPublisher,
    _mdx_safe,
    _shorten,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _write_job(
    root: Path,
    *,
    plan: dict | None = None,
    seo: dict | None = None,
    state: dict | None = None,
    article: str = "Some intro text.\n\nMore article body here that is reasonably long.",
    with_images_variant: bool = False,
) -> None:
    (root / "plan").mkdir(parents=True, exist_ok=True)
    (root / "seo").mkdir(parents=True, exist_ok=True)
    (root / "final").mkdir(parents=True, exist_ok=True)

    default_plan = {
        "chosen_angle": {
            "title": "The Default Title",
            "description": "A description of the angle. It has two sentences.",
            "target_audience": "general readers",
        },
        "headline_options": ["The Default Title", "Alt Headline"],
        "voice_guide": "Warm and clear",
    }
    (root / "plan" / "chosen_plan.json").write_text(json.dumps(plan or default_plan))

    default_seo = {
        "title_tag": {"suggested": "The Default Title"},
        "meta_description": {"suggested": "A crisp meta description."},
        "primary_keyword": {"keyword": "science"},
        "secondary_keywords": [{"keyword": "space"}],
    }
    (root / "seo" / "seo_report.json").write_text(
        json.dumps(seo if seo is not None else default_seo)
    )

    (root / "state.json").write_text(json.dumps(state or {"preferences": {"style": "informative"}}))

    filename = "article_with_images.md" if with_images_variant else "article.md"
    (root / "final" / filename).write_text(article)


def _make_provider(response: str) -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(return_value=response)
    provider.model = "test-model"
    return provider


# ── publish() end to end ──────────────────────────────────────────────────────


class TestPublishEndToEnd:
    async def test_publish_writes_mdx_to_job_folder_by_default(self, tmp_path):
        _write_job(tmp_path)
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path))

        assert isinstance(result, PublishResult)
        assert result.mdx_path == tmp_path / "publish" / "the-default-title.mdx"
        assert result.mdx_path.exists()
        content = result.mdx_path.read_text()
        assert content.startswith("---\n")
        assert 'title: "The Default Title"' in content

    async def test_publish_writes_to_output_dir_when_given(self, tmp_path):
        _write_job(tmp_path)
        site_dir = tmp_path / "site"
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path), output_dir=str(site_dir))

        assert result.mdx_path == site_dir / "content" / "articles" / "the-default-title.mdx"
        assert result.mdx_path.exists()

    async def test_publish_prefers_article_with_images(self, tmp_path):
        _write_job(
            tmp_path, with_images_variant=True, article="![x](../images/a.png)\n\nBody text."
        )
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path))
        body = result.mdx_path.read_text()
        assert "/images/articles/the-default-title/a.png" in body

    async def test_publish_copies_images(self, tmp_path):
        _write_job(tmp_path)
        images_dir = tmp_path / "images"
        images_dir.mkdir()
        (images_dir / "main.png").write_bytes(b"fake-png-bytes")
        (images_dir / "prompts.json").write_text("{}")

        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path))

        assert result.images_dir is not None
        assert (result.images_dir / "main.png").exists()
        assert not (result.images_dir / "prompts.json").exists()

    async def test_publish_reports_validation_errors_for_bad_tags(self, tmp_path):
        # No provider and no keywords -> tags falls back to ["general"], which
        # is only 1 tag -> fails the 2-5 tag count rule.
        _write_job(tmp_path, seo={})
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path))
        assert any("tags count" in e for e in result.validation_errors)

    async def test_publish_derives_tags_via_provider(self, tmp_path):
        _write_job(tmp_path)
        provider = _make_provider(json.dumps(["science", "space"]))
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path), provider=provider)
        body = result.mdx_path.read_text()
        assert '"science"' in body
        assert '"space"' in body

    async def test_publish_drops_empty_subtitle_and_style(self, tmp_path):
        # Empty description -> empty subtitle; no preferences.style and no
        # voice_guide -> empty style. Both optional fields should be dropped.
        plan = {"chosen_angle": {"title": "T", "description": "", "target_audience": ""}}
        _write_job(tmp_path, plan=plan, state={"preferences": {}})
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path))
        body = result.mdx_path.read_text()
        assert "subtitle:" not in body
        assert "\nstyle:" not in body

    async def test_publish_flags_duplicate_slug_against_existing_site(self, tmp_path):
        site_dir = tmp_path / "site"
        articles_dir = site_dir / "content" / "articles"
        articles_dir.mkdir(parents=True)
        (articles_dir / "the-default-title.mdx").write_text(
            '---\ntags: ["science", "space"]\n---\nExisting body.'
        )
        _write_job(tmp_path)
        provider = _make_provider(json.dumps(["science", "space"]))
        publisher = SupplyChainPublisher()
        result = await publisher.publish(str(tmp_path), output_dir=str(site_dir), provider=provider)
        assert any("conflicts with existing article" in e for e in result.validation_errors)


# ── render() — the in-memory core both publish paths share ───────────────────


class TestRender:
    async def test_render_writes_nothing_to_disk(self, tmp_path):
        _write_job(tmp_path)
        result = await SupplyChainPublisher().render(str(tmp_path))

        assert isinstance(result, RenderedArticle)
        assert result.slug == "the-default-title"
        assert result.title == "The Default Title"
        assert result.mdx.startswith("---\n")
        assert not (tmp_path / "publish").exists()

    async def test_render_lists_site_relative_paths(self, tmp_path):
        _write_job(tmp_path)
        images_dir = tmp_path / "images"
        images_dir.mkdir()
        (images_dir / "b.png").write_bytes(b"b")
        (images_dir / "a.png").write_bytes(b"a")
        (images_dir / "prompts.json").write_text("{}")

        result = await SupplyChainPublisher().render(str(tmp_path))

        assert result.mdx_relpath == "content/articles/the-default-title.mdx"
        assert [i.name for i in result.images] == ["a.png", "b.png"]
        assert (
            result.image_relpath(result.images[0])
            == "public/images/articles/the-default-title/a.png"
        )

    async def test_render_passes_validation_for_a_real_jobs_data(self, tmp_path):
        """The 2026-10-24 job that couldn't be published: a plain-string SEO
        report, a 78-char first headline (also the angle title), and a tagger
        that fenced its JSON. It must now render with no validation errors."""
        long = "No Big Bang, No Big Bang: Why the Universe Might End in Silence, Not Explosion"
        plan = {
            "chosen_angle": {
                "title": long,
                "description": "The universe may end in silence. Not fire.",
                "target_audience": "curious readers",
            },
            "headline_options": [
                long,
                "The Universe Won't Explode—It Will Just Run Out of Steam",
                "Heat Death: The Quietest Possible Ending to Everything",
            ],
        }
        seo = {
            "primary_keyword": "how will the world end",
            "secondary_keywords": ["heat death of the universe", "big freeze theory"],
            "title_tag": "How Will the World End? The Science of Heat Death",
            "meta_description": "Not fire, but silence. Why physics suggests heat death.",
        }
        _write_job(tmp_path, plan=plan, seo=seo)
        provider = _make_provider('```json\n["space", "science"]\n```')

        result = await SupplyChainPublisher().render(str(tmp_path), provider=provider)

        assert result.validation_errors == []
        assert result.title == "The Universe Won't Explode—It Will Just Run Out of Steam"
        assert result.slug == "how-will-the-world-end-the-science-of-heat-death"
        assert 'seoTitle: "How Will the World End? The Science of Heat Death"' in result.mdx
        assert "Not fire, but silence." in result.mdx

    async def test_render_flags_slug_already_on_the_site(self, tmp_path):
        _write_job(tmp_path)
        result = await SupplyChainPublisher().render(
            str(tmp_path), existing_slugs={"the-default-title"}
        )
        assert any("conflicts with existing article" in e for e in result.validation_errors)


# ── _load_json / _load_article ────────────────────────────────────────────────


class TestLoading:
    def test_load_json_missing_file_returns_empty_dict(self, tmp_path):
        assert SupplyChainPublisher._load_json(tmp_path / "missing.json") == {}

    def test_load_json_reads_existing_file(self, tmp_path):
        p = tmp_path / "x.json"
        p.write_text('{"a": 1}')
        assert SupplyChainPublisher._load_json(p) == {"a": 1}

    def test_load_article_prefers_with_images(self, tmp_path):
        final = tmp_path / "final"
        final.mkdir()
        (final / "article.md").write_text("plain")
        (final / "article_with_images.md").write_text("with images")
        assert SupplyChainPublisher._load_article(tmp_path) == "with images"

    def test_load_article_falls_back_to_plain(self, tmp_path):
        final = tmp_path / "final"
        final.mkdir()
        (final / "article.md").write_text("plain only")
        assert SupplyChainPublisher._load_article(tmp_path) == "plain only"

    def test_load_article_raises_when_neither_exists(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            SupplyChainPublisher._load_article(tmp_path)


# ── _normalize_seo ────────────────────────────────────────────────────────────


class TestNormalizeSeo:
    def test_passthrough_already_canonical(self):
        seo = {"primary_keyword": {"keyword": "ai"}, "secondary_keywords": [{"keyword": "space"}]}
        assert SupplyChainPublisher._normalize_seo(seo) == seo

    def test_unwraps_seo_analysis_wrapper(self):
        raw = {"seo_analysis": {"primary_keyword": {"keyword": "ai"}}}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["primary_keyword"] == {"keyword": "ai"}

    def test_promotes_nested_keywords_block(self):
        raw = {"keywords": {"primary_keyword": "ai", "secondary_keywords": ["space", "science"]}}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["primary_keyword"] == {"keyword": "ai"}
        assert result["secondary_keywords"] == [{"keyword": "space"}, {"keyword": "science"}]

    def test_promotes_nested_keywords_block_with_dict_shapes(self):
        raw = {
            "keywords": {
                "primary_keyword": {"keyword": "ai"},
                "secondary_keywords": [{"keyword": "space"}, "loose-string"],
            }
        }
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["primary_keyword"] == {"keyword": "ai"}
        assert result["secondary_keywords"] == [{"keyword": "space"}, {"keyword": "loose-string"}]

    def test_normalizes_string_primary_keyword(self):
        raw = {"primary_keyword": "ai"}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["primary_keyword"] == {"keyword": "ai"}

    def test_normalizes_string_secondary_keywords(self):
        raw = {"secondary_keywords": ["space", "science"]}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["secondary_keywords"] == [{"keyword": "space"}, {"keyword": "science"}]

    def test_normalizes_suggested_title_tag_variant(self):
        raw = {"suggested_title_tag": "A Title"}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["title_tag"] == {"suggested": "A Title"}

    def test_normalizes_suggested_meta_description_variant(self):
        raw = {"suggested_meta_description": "A description."}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["meta_description"] == {"suggested": "A description."}

    def test_normalizes_plain_string_title_tag_and_meta_description(self):
        """The shape a real SEO agent run produced: the suggestion itself as a
        string, not under "suggested" — previously read as no suggestion."""
        raw = {"title_tag": "How Will the World End?", "meta_description": "Not fire, but silence."}
        result = SupplyChainPublisher._normalize_seo(raw)
        assert result["title_tag"] == {"suggested": "How Will the World End?"}
        assert result["meta_description"] == {"suggested": "Not fire, but silence."}


# ── _generate_slug ────────────────────────────────────────────────────────────


class TestGenerateSlug:
    def test_basic_slug(self):
        assert SupplyChainPublisher._generate_slug("Hello World") == "hello-world"

    def test_strips_special_characters(self):
        assert SupplyChainPublisher._generate_slug("Hello, World! #1") == "hello-world-1"

    def test_collapses_repeated_hyphens(self):
        assert SupplyChainPublisher._generate_slug("Hello --- World") == "hello-world"

    def test_truncates_long_titles_on_word_boundary(self):
        title = "word " * 20  # way over 60 chars
        slug = SupplyChainPublisher._generate_slug(title)
        assert len(slug) <= 60
        assert not slug.endswith("-")

    def test_truncates_without_word_boundary_when_no_early_hyphen(self):
        title = "a" * 80
        slug = SupplyChainPublisher._generate_slug(title)
        assert len(slug) == 60


# ── _resolve_title / _resolve_style ──────────────────────────────────────────


class TestResolveTitle:
    def test_prefers_headline_options(self):
        plan = {"headline_options": ["First Headline"], "chosen_angle": {"title": "Angle Title"}}
        assert SupplyChainPublisher._resolve_title(plan, "SEO Title") == "First Headline"

    def test_falls_back_to_angle_title(self):
        plan = {"headline_options": [], "chosen_angle": {"title": "Angle Title"}}
        assert SupplyChainPublisher._resolve_title(plan, "SEO Title") == "Angle Title"

    def test_falls_back_to_seo_title(self):
        plan = {"headline_options": [], "chosen_angle": {}}
        assert SupplyChainPublisher._resolve_title(plan, "SEO Title") == "SEO Title"

    def test_falls_back_to_untitled(self):
        assert SupplyChainPublisher._resolve_title({}, "") == "Untitled Article"

    def test_skips_headlines_over_the_limit(self):
        long = "No Big Bang, No Big Bang: Why the Universe Might End in Silence, Not Explosion"
        plan = {"headline_options": [long, "The Universe Won't Explode"]}
        assert len(long) > 70
        assert SupplyChainPublisher._resolve_title(plan, "") == "The Universe Won't Explode"

    def test_shortens_when_nothing_fits(self):
        plan = {"headline_options": ["word " * 30], "chosen_angle": {"title": "x" * 80}}
        title = SupplyChainPublisher._resolve_title(plan, "")
        assert len(title) <= 70
        assert title == ("word " * 14).strip()


class TestResolveSeoTitle:
    def test_uses_the_seo_suggestion_when_it_fits(self):
        assert (
            SupplyChainPublisher._resolve_seo_title({}, "SEO Title", "Article Title") == "SEO Title"
        )

    def test_long_suggestion_falls_back_to_the_title(self):
        seo = "S" * 61
        assert SupplyChainPublisher._resolve_seo_title({}, seo, "Article Title") == "Article Title"

    def test_then_to_any_fitting_headline(self):
        plan = {"headline_options": ["H" * 65, "Short Headline"]}
        assert SupplyChainPublisher._resolve_seo_title(plan, "", "T" * 65) == "Short Headline"

    def test_shortens_when_nothing_fits(self):
        seo = "How Will the World End? The Science of Heat Death and the Big Freeze"
        result = SupplyChainPublisher._resolve_seo_title({}, seo, "T" * 65)
        assert result == "How Will the World End? The Science of Heat Death and the"
        assert len(result) <= 60


class TestShorten:
    def test_fits_already(self):
        assert _shorten("Short", 10) == "Short"

    def test_cuts_at_a_word_boundary_and_drops_dangling_punctuation(self):
        assert _shorten("Heat Death: The Quietest Ending", 12) == "Heat Death"

    def test_a_single_long_word_is_cut_hard(self):
        assert _shorten("x" * 20, 8) == "x" * 8


class TestResolveStyle:
    def test_prefers_preferences_style(self):
        state = {"preferences": {"style": "storytelling"}}
        assert SupplyChainPublisher._resolve_style(state, {}) == "storytelling"

    def test_falls_back_to_voice_guide_summary(self):
        plan = {"voice_guide": "Warm and conversational throughout the piece"}
        assert SupplyChainPublisher._resolve_style({}, plan) == "Warm and conversational"

    def test_falls_back_to_empty_string(self):
        assert SupplyChainPublisher._resolve_style({}, {}) == ""


# ── _derive_tags ──────────────────────────────────────────────────────────────


class TestDeriveTags:
    async def test_no_provider_returns_general(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        tags = await SupplyChainPublisher._derive_tags(seo, {}, None)
        assert tags == ["general"]

    async def test_no_keywords_still_tags_from_the_angle(self):
        provider = _make_provider(json.dumps(["space", "science"]))
        plan = {"chosen_angle": {"title": "Heat death", "description": "How the cosmos ends"}}
        tags = await SupplyChainPublisher._derive_tags({}, plan, provider)
        assert tags == ["space", "science"]
        prompt = provider.complete.call_args.kwargs["user_prompt"]
        assert "Angle: How the cosmos ends" in prompt
        assert "(none)" in prompt

    async def test_fenced_json_is_parsed(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider('```json\n["space", "science"]\n```')
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["space", "science"]

    async def test_a_single_tag_gets_general_as_its_second(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider(json.dumps(["space", "space", "made-up"]))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["space", "general"]

    async def test_too_few_usable_tags_is_logged(self, caplog):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider(json.dumps(["general"]))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["general"]
        assert "too few usable tags" in caplog.text

    async def test_success_path_filters_to_vocabulary(self):
        seo = {"primary_keyword": {"keyword": "ai"}, "secondary_keywords": [{"keyword": "space"}]}
        provider = _make_provider(json.dumps(["ai", "space", "not-a-real-tag"]))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["ai", "space"]

    async def test_dict_wrapped_response(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider(json.dumps({"tags": ["ai", "technology"]}))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["ai", "technology"]

    async def test_all_invalid_tags_falls_back_to_general(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider(json.dumps(["invented-tag"]))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["general"]

    async def test_provider_failure_falls_back_to_general(self, caplog):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider("not valid json")
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert tags == ["general"]
        assert "Tag mapping via" in caplog.text

    async def test_caps_at_five_tags(self):
        seo = {"primary_keyword": {"keyword": "ai"}}
        provider = _make_provider(json.dumps(TAG_VOCABULARY[:8]))
        tags = await SupplyChainPublisher._derive_tags(seo, {}, provider)
        assert len(tags) == 5


# ── _assemble_keywords ────────────────────────────────────────────────────────


class TestAssembleKeywords:
    def test_dict_primary_and_dict_secondary(self):
        seo = {"primary_keyword": {"keyword": "ai"}, "secondary_keywords": [{"keyword": "space"}]}
        assert SupplyChainPublisher._assemble_keywords(seo) == ["ai", "space"]

    def test_string_primary(self):
        seo = {"primary_keyword": "ai"}
        assert SupplyChainPublisher._assemble_keywords(seo) == ["ai"]

    def test_string_secondary(self):
        seo = {"secondary_keywords": ["space", "science"]}
        assert SupplyChainPublisher._assemble_keywords(seo) == ["space", "science"]

    def test_empty_falls_back_to_general(self):
        assert SupplyChainPublisher._assemble_keywords({}) == ["general"]


# ── _process_body ─────────────────────────────────────────────────────────────


class TestProcessBody:
    def test_rewrites_relative_image_paths(self):
        text = "![alt text](../images/pic.png)"
        result = SupplyChainPublisher._process_body(text, "my-slug")
        assert result == "![alt text](/images/articles/my-slug/pic.png)"

    def test_downgrades_h1_and_h2(self):
        text = "# Title\n## Subtitle\n### Already h3\nParagraph."
        result = SupplyChainPublisher._process_body(text, "slug")
        lines = result.split("\n")
        assert lines[0] == "### Title"
        assert lines[1] == "### Subtitle"
        assert lines[2] == "### Already h3"
        assert lines[3] == "Paragraph."

    def test_body_is_made_mdx_safe(self):
        """The pipeline's own section markers broke a real site build
        ("Unexpected character `!` before name")."""
        text = "<!-- section:intro -->\n## Intro\nA {b} < c"
        assert SupplyChainPublisher._process_body(text, "s") == "\n### Intro\nA \\{b\\} \\< c"


class TestMdxSafe:
    def test_drops_html_comments_even_across_lines(self):
        assert _mdx_safe("a<!-- one -->b\n<!--\ntwo\n-->c") == "ab\nc"

    def test_escapes_jsx_and_expression_characters_in_prose(self):
        assert _mdx_safe("I <3 {curly} things") == "I \\<3 \\{curly\\} things"

    def test_turns_autolinks_into_links(self):
        assert _mdx_safe("see <https://x.example/a?b=1>") == (
            "see [https://x.example/a?b=1](https://x.example/a?b=1)"
        )

    def test_leaves_inline_code_alone(self):
        assert _mdx_safe("run `f({a: 1}) < 2` now {x}") == "run `f({a: 1}) < 2` now \\{x\\}"

    def test_leaves_double_backtick_code_alone(self):
        assert _mdx_safe("``a ` {b}`` {c}") == "``a ` {b}`` \\{c\\}"

    def test_leaves_fenced_code_blocks_alone(self):
        text = "{a}\n```py\nd = {1: 2} < 3\n<!-- kept -->\n```\n~~~\n{x}\n~~~\n{b}"
        assert _mdx_safe(text) == (
            "\\{a\\}\n```py\nd = {1: 2} < 3\n<!-- kept -->\n```\n~~~\n{x}\n~~~\n\\{b\\}"
        )

    def test_already_escaped_characters_stay_single_escaped(self):
        assert _mdx_safe("\\{ok\\}") == "\\{ok\\}"

    def test_plain_markdown_is_unchanged(self):
        text = "### Heading\n\n**Bold** and [link](/a) and ![img](/i.png) — fine."
        assert _mdx_safe(text) == text


# ── _copy_images ──────────────────────────────────────────────────────────────


class TestCopyImages:
    def test_returns_false_when_src_missing(self, tmp_path):
        assert SupplyChainPublisher._copy_images(tmp_path / "nope", tmp_path / "dest") is False

    def test_returns_false_when_no_real_images(self, tmp_path):
        src = tmp_path / "images"
        src.mkdir()
        (src / "prompts.json").write_text("{}")
        assert SupplyChainPublisher._copy_images(src, tmp_path / "dest") is False

    def test_copies_images_excluding_metadata_files(self, tmp_path):
        src = tmp_path / "images"
        src.mkdir()
        (src / "main.png").write_bytes(b"data")
        (src / "prompts.json").write_text("{}")
        (src / "article_with_placeholders.md").write_text("x")

        dest = tmp_path / "dest"
        assert SupplyChainPublisher._copy_images(src, dest) is True
        assert (dest / "main.png").exists()
        assert not (dest / "prompts.json").exists()
        assert not (dest / "article_with_placeholders.md").exists()


# ── _render_mdx ────────────────────────────────────────────────────────────────


class TestRenderMdx:
    def test_renders_list_field(self):
        result = SupplyChainPublisher._render_mdx({"tags": ["a", "b"]}, "body")
        assert 'tags: ["a", "b"]' in result

    def test_renders_int_field(self):
        result = SupplyChainPublisher._render_mdx({"readingTime": 5}, "body")
        assert "readingTime: 5" in result

    def test_quotes_plain_string(self):
        result = SupplyChainPublisher._render_mdx({"title": "Plain Title"}, "body")
        assert 'title: "Plain Title"' in result

    def test_escapes_special_characters_in_string(self):
        result = SupplyChainPublisher._render_mdx({"title": 'Has: a "colon" & quote'}, "body")
        assert result.count('title: "') == 1
        assert '\\"colon\\"' in result

    def test_includes_body_after_frontmatter(self):
        result = SupplyChainPublisher._render_mdx({"title": "T"}, "Body content.")
        assert result.endswith("Body content.")
        assert result.startswith("---\n")

    def test_renders_other_types_via_str(self):
        result = SupplyChainPublisher._render_mdx({"readingTime": 3.5}, "body")
        assert "readingTime: 3.5" in result


# ── _validate ──────────────────────────────────────────────────────────────


class TestValidate:
    def _fm(self, **overrides) -> dict:
        base = {
            "title": "A Reasonable Title",
            "seoTitle": "A Reasonable Title",
            "seoDescription": "A reasonable description.",
            "excerpt": "A reasonable excerpt.",
            "tags": ["science", "space"],
            "keywords": ["science", "space"],
        }
        base.update(overrides)
        return base

    def test_valid_frontmatter_has_no_errors(self):
        errors = SupplyChainPublisher._validate(self._fm(), "Body text.", "slug", set())
        assert errors == []

    def test_title_too_long(self):
        errors = SupplyChainPublisher._validate(self._fm(title="x" * 71), "Body.", "slug", set())
        assert any("title exceeds 70 chars" in e for e in errors)

    def test_seo_title_too_long(self):
        errors = SupplyChainPublisher._validate(self._fm(seoTitle="x" * 61), "Body.", "slug", set())
        assert any("seoTitle exceeds 60 chars" in e for e in errors)

    def test_seo_description_too_long(self):
        errors = SupplyChainPublisher._validate(
            self._fm(seoDescription="x" * 156), "Body.", "slug", set()
        )
        assert any("seoDescription exceeds 155 chars" in e for e in errors)

    def test_excerpt_too_long(self):
        errors = SupplyChainPublisher._validate(self._fm(excerpt="x" * 201), "Body.", "slug", set())
        assert any("excerpt exceeds 200 chars" in e for e in errors)

    def test_too_few_tags(self):
        errors = SupplyChainPublisher._validate(self._fm(tags=["one"]), "Body.", "slug", set())
        assert any("tags count is 1" in e for e in errors)

    def test_too_many_tags(self):
        errors = SupplyChainPublisher._validate(
            self._fm(tags=["a", "b", "c", "d", "e", "f"]), "Body.", "slug", set()
        )
        assert any("tags count is 6" in e for e in errors)

    def test_too_few_keywords(self):
        errors = SupplyChainPublisher._validate(self._fm(keywords=["one"]), "Body.", "slug", set())
        assert any("keywords count is 1" in e for e in errors)

    def test_heading_in_body_flagged(self):
        errors = SupplyChainPublisher._validate(self._fm(), "# A Heading\nBody.", "slug", set())
        assert any("h1/h2 heading found in body" in e for e in errors)

    def test_duplicate_slug_flagged(self):
        errors = SupplyChainPublisher._validate(self._fm(), "Body.", "my-slug", {"my-slug"})
        assert any("conflicts with existing article" in e for e in errors)


# ── _collect_warnings ──────────────────────────────────────────────────────


class TestCollectWarnings:
    def _fm(self, **overrides) -> dict:
        base = {"seoTitle": "Short Title"}
        base.update(overrides)
        return base

    def test_tag_outside_vocabulary_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), "word " * 900, {}, ["not-a-tag"], set(), tmp_path
        )
        assert any("not in the standard vocabulary" in w for w in warnings)

    def test_new_tag_not_yet_used_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), "word " * 900, {}, ["science"], {"space"}, tmp_path
        )
        assert any("hasn't been used in any existing article yet" in w for w in warnings)

    def test_short_article_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), "short body", {"primary_keyword": {}}, ["science"], set(), tmp_path
        )
        assert any("Article is short" in w for w in warnings)

    def test_long_article_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), "word " * 4001, {"primary_keyword": {}}, ["science"], set(), tmp_path
        )
        assert any("Article is long" in w for w in warnings)

    def test_missing_seo_report_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), "word " * 900, {}, ["science"], set(), tmp_path
        )
        assert any("SEO report missing" in w for w in warnings)

    def test_missing_referenced_image_warns(self, tmp_path):
        images_dir = tmp_path / "images"
        images_dir.mkdir()
        body = "![alt](/images/articles/slug/missing.png)\n" + "word " * 900
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(), body, {"primary_keyword": {}}, ["science"], set(), tmp_path
        )
        assert any("missing from images/" in w for w in warnings)

    def test_long_seo_title_warns(self, tmp_path):
        warnings = SupplyChainPublisher._collect_warnings(
            self._fm(seoTitle="x" * 61),
            "word " * 900,
            {"primary_keyword": {}},
            ["science"],
            set(),
            tmp_path,
        )
        assert any("seoTitle exceeds 60 chars" in w for w in warnings)


# ── _scan_existing_articles ──────────────────────────────────────────────────


class TestScanExistingArticles:
    def test_no_articles_dir_returns_empty(self, tmp_path):
        tags, slugs = SupplyChainPublisher._scan_existing_articles(tmp_path)
        assert tags == set()
        assert slugs == set()

    def test_scans_tags_and_slugs_from_mdx_files(self, tmp_path):
        articles_dir = tmp_path / "content" / "articles"
        articles_dir.mkdir(parents=True)
        (articles_dir / "my-article.mdx").write_text(
            '---\ntitle: "T"\ntags: ["science", "space"]\n---\nBody.'
        )
        tags, slugs = SupplyChainPublisher._scan_existing_articles(tmp_path)
        assert tags == {"science", "space"}
        assert slugs == {"my-article"}

    def test_handles_article_without_tags_field(self, tmp_path):
        articles_dir = tmp_path / "content" / "articles"
        articles_dir.mkdir(parents=True)
        (articles_dir / "no-tags.mdx").write_text('---\ntitle: "T"\n---\nBody.')
        tags, slugs = SupplyChainPublisher._scan_existing_articles(tmp_path)
        assert tags == set()
        assert slugs == {"no-tags"}


# ── _deep_get ─────────────────────────────────────────────────────────────────


class TestDeepGet:
    def test_nested_access(self):
        d = {"a": {"b": "value"}}
        assert SupplyChainPublisher._deep_get(d, "a.b") == "value"

    def test_missing_key_returns_default(self):
        assert SupplyChainPublisher._deep_get({}, "a.b", "fallback") == "fallback"

    def test_non_dict_intermediate_returns_default(self):
        d = {"a": "not-a-dict"}
        assert SupplyChainPublisher._deep_get(d, "a.b", "fallback") == "fallback"

    def test_none_value_returns_default(self):
        d = {"a": {"b": None}}
        assert SupplyChainPublisher._deep_get(d, "a.b", "fallback") == "fallback"

    def test_non_string_value_is_stringified(self):
        d = {"a": {"b": 42}}
        assert SupplyChainPublisher._deep_get(d, "a.b") == "42"


# ── _first_sentence ───────────────────────────────────────────────────────────


class TestFirstSentence:
    def test_extracts_first_sentence(self):
        text = "This is the first sentence. This is the second."
        assert SupplyChainPublisher._first_sentence(text) == "This is the first sentence."

    def test_skips_blank_lines_and_images_and_headings(self):
        text = "\n\n![alt](x.png)\n# Heading\n<!-- comment -->\nActual prose sentence here."
        assert SupplyChainPublisher._first_sentence(text) == "Actual prose sentence here."

    def test_truncates_long_sentence_on_word_boundary(self):
        # The regex only matches punctuation followed by whitespace, so the
        # long first sentence needs a second sentence after it to match at all.
        text = (
            "This is a very long first sentence that keeps going for quite a "
            "while before it finally ends. Then a second sentence follows."
        )
        result = SupplyChainPublisher._first_sentence(text, max_len=40)
        assert len(result) <= 40
        assert not result.endswith(" ")

    def test_falls_back_to_raw_line_without_punctuation(self):
        text = "no punctuation here at all"
        assert (
            SupplyChainPublisher._first_sentence(text, max_len=100) == "no punctuation here at all"
        )

    def test_no_prose_lines_falls_back_to_truncated_text(self):
        text = "![only an image](x.png)"
        result = SupplyChainPublisher._first_sentence(text, max_len=10)
        assert result == text[:10].strip()
