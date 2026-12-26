"""Tests for the shared pricing table (arti_core/utils/pricing.py)."""

from __future__ import annotations

import pytest

from arti_core.utils.pricing import TOKEN_COST, calc_cost


class TestListPrices:
    """Spot-check published list prices so silent table edits fail loudly."""

    @pytest.mark.parametrize(
        ("model", "input_price", "output_price"),
        [
            ("claude-fable-5", 10.00, 50.00),
            ("claude-opus-5", 5.00, 25.00),
            ("claude-sonnet-5", 2.00, 10.00),
            ("claude-sonnet-4-6", 3.00, 15.00),
            ("claude-haiku-4-5", 1.00, 5.00),  # was wrongly 0.80/4.00 (Haiku 3.5's price)
            ("gpt-5.6-sol", 5.00, 30.00),
            ("gpt-5.4", 2.50, 15.00),
            ("gpt-5-nano", 0.05, 0.40),
            ("o3", 2.00, 8.00),
        ],
    )
    def test_price_per_million(self, model, input_price, output_price):
        assert TOKEN_COST[model] == (input_price, output_price)

    def test_calc_cost_uses_the_split(self):
        # 1M in + 1M out on claude-sonnet-5 = $2 + $10
        assert calc_cost("claude-sonnet-5", 1_000_000, 1_000_000) == pytest.approx(12.00)


class TestPrefixFallback:
    def test_dated_snapshot_prices_as_its_base_model(self):
        dated = calc_cost("claude-sonnet-5-20260301", 1_000_000, 0)
        assert dated == calc_cost("claude-sonnet-5", 1_000_000, 0)

    def test_longest_prefix_wins(self):
        # "gpt-5.4-2026..." matches both "gpt-5" and "gpt-5.4" — must take 5.4.
        assert calc_cost("gpt-5.4-20260710", 1_000_000, 0) == pytest.approx(2.50)

    def test_unknown_model_uses_default(self):
        assert calc_cost("mystery-model-9000", 1_000_000, 0) == pytest.approx(2.50)


class TestOpenRouterPrefixStripping:
    """OpenRouter model ids are "provider/model" — stripping the provider
    prefix before matching is an approximation, not exact billing."""

    def test_prefixed_id_prices_as_its_bare_model(self):
        prefixed = calc_cost("anthropic/claude-sonnet-4-6", 1_000_000, 0)
        bare = calc_cost("claude-sonnet-4-6", 1_000_000, 0)
        assert prefixed == bare == pytest.approx(3.00)

    def test_existing_slash_key_still_matches_exactly(self):
        # qwen/qwen3.6-plus is already a full exact key in the table — must
        # not be treated as "provider/model" and stripped.
        assert calc_cost("qwen/qwen3.6-plus", 1_000_000, 0) == pytest.approx(0.50)

    def test_unrecognized_prefixed_id_uses_default(self):
        assert calc_cost("some-vendor/totally-unknown-model", 1_000_000, 0) == pytest.approx(2.50)


class TestOpenRouterFreeSuffix:
    """ ":free" is OpenRouter's own convention for a zero-cost variant — seen
    in production reporting a fabricated non-zero cost for
    "openai/gpt-oss-20b:free" because the base model isn't in this table at
    all and silently fell back to _DEFAULT_PRICE."""

    def test_free_suffix_is_zero_cost_even_when_base_model_is_unknown(self):
        assert calc_cost("openai/gpt-oss-20b:free", 1_000_000, 1_000_000) == 0.0

    def test_free_suffix_is_zero_cost_even_when_base_model_is_a_real_priced_model(self):
        # The base model existing (and not being free) must not matter —
        # ":free" always means this specific call was billed at zero.
        assert calc_cost("anthropic/claude-sonnet-4-6:free", 1_000_000, 1_000_000) == 0.0


class TestImageCost:
    def test_preview_suffix_prices_as_base_model(self):
        from arti_core.utils.pricing import calc_image_cost

        # The model actually recorded in usage.json by real runs.
        assert calc_image_cost("gemini-3.1-flash-image-preview", 2) == pytest.approx(0.134)

    def test_lite_image_is_not_shadowed_by_the_flash_prefix(self):
        from arti_core.utils.pricing import calc_image_cost

        assert calc_image_cost("gemini-3.1-flash-lite-image", 1) == pytest.approx(0.0336)

    def test_unknown_model_uses_legacy_flat_rate(self):
        from arti_core.utils.pricing import calc_image_cost

        assert calc_image_cost("imagen-3.0-generate-001", 1) == pytest.approx(0.04)
        assert calc_image_cost("who-knows", 3) == pytest.approx(0.12)

    @pytest.mark.parametrize(
        ("model", "input_price", "output_price"),
        [
            ("gemini-3.7-flash", 0.75, 3.75),
            ("gemini-3.5-flash", 1.50, 9.00),
            ("gemini-3.1-pro", 2.00, 12.00),
            ("gemini-2.5-pro", 1.25, 10.00),
            ("gemini-2.5-flash-lite", 0.10, 0.40),
        ],
    )
    def test_gemini_list_prices(self, model, input_price, output_price):
        assert TOKEN_COST[model] == (input_price, output_price)
