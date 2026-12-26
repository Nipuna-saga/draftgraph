"""LLM token pricing, shared by cost-reporting call sites (Orchestrator's
per-session usage table, JobRegistry's cost estimate).

OpenAI and Anthropic figures are the published standard-tier list prices
(per 1M tokens) as of 2026-08. Prompt-cache discounts are deliberately not
modelled: providers report cached and uncached input together in the usage
counters this table is applied to, so cache-aware math would be false
precision — list-price input is the conservative upper bound.
"""

from __future__ import annotations

# (input_price, output_price) per 1M tokens
TOKEN_COST: dict[str, tuple[float, float]] = {
    # Anthropic
    "claude-fable-5": (10.00, 50.00),
    "claude-mythos-5": (10.00, 50.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-opus-4-5": (5.00, 25.00),
    "claude-opus-4-1": (15.00, 75.00),
    "claude-opus-4": (15.00, 75.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-haiku-3-5": (0.80, 4.00),
    # OpenAI
    "gpt-5.6-sol": (5.00, 30.00),
    "gpt-5.6-terra": (2.00, 12.00),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-5.5": (5.00, 30.00),
    "gpt-5.5-pro": (30.00, 180.00),
    "gpt-5.4": (2.50, 15.00),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.4-pro": (30.00, 180.00),
    "gpt-5.2": (1.75, 14.00),
    "gpt-5.2-pro": (21.00, 168.00),
    "gpt-5.1": (1.25, 10.00),
    "gpt-5": (1.25, 10.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5-nano": (0.05, 0.40),
    "gpt-5-pro": (15.00, 120.00),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "o4-mini": (1.10, 4.40),
    "o3": (2.00, 8.00),
    "o3-mini": (1.10, 4.40),
    "o3-pro": (20.00, 80.00),
    "o1": (15.00, 60.00),
    "o1-pro": (150.00, 600.00),
    # Google — published paid-tier prices as of 2026-08. Gemini 3.6/3.7 Flash
    # are promotional through 2026-12-31 (they double on 2027-01-01), and the
    # 3.1/2.5 Pro figures are the <=200k-token-prompt tier; long-context uplift
    # is not modelled because the usage counters don't record prompt sizes.
    "gemini-3.7-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-pro": (2.00, 12.00),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3-flash": (0.50, 3.00),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    # Others (approximate)
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "qwen-max": (0.40, 1.60),
    "qwen-plus": (0.08, 0.29),
    "qwen-turbo": (0.02, 0.10),
    "qwen/qwen3.6-plus": (0.50, 3.00),
}
_DEFAULT_PRICE = (2.50, 10.00)

# Per-image generation cost by model (1K-resolution output where tiered).
IMAGE_COST: dict[str, float] = {
    "gemini-3.1-flash-image": 0.067,
    "gemini-3.1-flash-lite-image": 0.0336,
    "gemini-3-pro-image": 0.134,
    "gemini-2.5-flash-image": 0.039,
    "imagen": 0.04,  # Imagen 3 standard quality
}
IMAGEN_COST_PER_IMAGE = 0.04  # legacy flat rate, used when the model is unknown


def calc_image_cost(model: str, count: int) -> float:
    """Cost in USD for `count` generated images, longest-prefix matched so
    preview suffixes (gemini-3.1-flash-image-preview) price as the base model."""
    best = ""
    for key in IMAGE_COST:
        if model.startswith(key) and len(key) > len(best):
            best = key
    per_image = IMAGE_COST[best] if best else IMAGEN_COST_PER_IMAGE
    return count * per_image


def _match(model: str) -> tuple[float, float] | None:
    exact = TOKEN_COST.get(model)
    if exact is not None:
        return exact
    best = ""
    for key in TOKEN_COST:
        if model.startswith(key) and len(key) > len(best):
            best = key
    return TOKEN_COST[best] if best else None


def _price_for(model: str) -> tuple[float, float]:
    """Exact match first, then longest prefix — so dated snapshot ids like
    "claude-sonnet-5-20260301" price as their base model rather than silently
    falling back to the default.

    OpenRouter-routed models (an admin-configurable option — see
    arti_core/jobs/registry.py's model_settings) carry an id like
    "anthropic/claude-sonnet-4.6", which won't match this table's bare-name
    keys directly. Stripping the "provider/" prefix and retrying is a cheap
    approximation, not an exact price — it ignores any markup OpenRouter
    itself applies, and the suffix naming isn't guaranteed to line up with
    this table's own model-id spelling. Good enough for cost *estimates*;
    not a substitute for OpenRouter's own billing.

    A ":free" suffix is OpenRouter's own convention for a zero-cost variant
    (e.g. "openai/gpt-oss-20b:free") — checked before any table lookup,
    since the base model name (without the suffix) is often a real paid
    model, or not in this table at all and would otherwise silently fall
    back to _DEFAULT_PRICE and report a fabricated non-zero cost for
    something that actually cost nothing.
    """
    if model.endswith(":free"):
        return (0.0, 0.0)
    found = _match(model)
    if found is not None:
        return found
    if "/" in model:
        found = _match(model.split("/", 1)[1])
        if found is not None:
            return found
    return _DEFAULT_PRICE


def calc_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Cost in USD given a known input/output token split."""
    in_price, out_price = _price_for(model)
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price
