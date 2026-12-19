"""Anthropic and OpenAI API list prices for the "API list-price equivalent" in usage rows.

This is what the tokens would cost on the pay-as-you-go APIs, not what a
subscription plan actually charges. Models absent from these tables stay unpriced
(counted in ``unpriced`` turns instead of guessing a price). Prices change: check
``SOURCE`` / ``OPENAI_SOURCE`` and bump the ``CHECKED`` dates when updating.
"""

from __future__ import annotations

from typing import Any

SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
CHECKED = "2026-10-12"
OPENAI_SOURCE = "https://developers.openai.com/api/docs/pricing"
OPENAI_CHECKED = "2026-10-20"

# Model id -> $ per million tokens:
# (base input, 5-minute cache write, 1-hour cache write, cache read, output).
_OPUS_45 = (5, 6.25, 10, 0.50, 25)
_OPUS_4 = (15, 18.75, 30, 1.50, 75)
_SONNET_4 = (3, 3.75, 6, 0.30, 15)

PRICES: dict[str, tuple[float, float, float, float, float]] = {
    "claude-fable-5-1": (10, 12.50, 20, 0.25, 50),
    "claude-mythos-5-1": (10, 12.50, 20, 0.25, 50),
    "claude-fable-5": (10, 12.50, 20, 1, 50),
    "claude-mythos-5": (10, 12.50, 20, 1, 50),
    "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": _OPUS_45,
    "claude-opus-4-8": _OPUS_45,
    "claude-opus-4-7": _OPUS_45,
    "claude-opus-4-6": _OPUS_45,
    "claude-opus-4-5": _OPUS_45,
    "claude-opus-4-1": _OPUS_4,
    "claude-opus-4": _OPUS_4,
    "claude-sonnet-5-5": (2, 2.50, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.50, 4, 0.20, 10),
    "claude-sonnet-4-6": _SONNET_4,
    "claude-sonnet-4-5": _SONNET_4,
    "claude-sonnet-4": _SONNET_4,
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),  # prompts up to 100,000 tokens
    "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
    "claude-3-5-haiku": (0.80, 1, 1.60, 0.08, 4),
}

# $ per million tokens: (uncached input, output, cached input).
# Codex input_tokens includes cached input, so callers subtract cached input
# before invoking openai_cost().
OPENAI_PRICES: dict[str, tuple[float, float, float]] = {
    "gpt-6-astra": (10, 50, 1),
    "gpt-6.1-sol": (2, 10, 0.10),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-5.3-codex": (1.75, 14, 0.175),
}

# Haiku 5.5 prices a request whose prompt (input + cache reads + cache writes) exceeds 100,000 tokens higher.
LONG_PROMPT: dict[str, tuple[int, tuple[float, float, float, float, float]]] = {
    "claude-haiku-5-5": (100_000, (0.50, 0.625, 1, 0.05, 2.50)),
}

# Fast mode ($ per million input, output); cache multipliers scale in proportion to input price.
FAST: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (8, 40),
    "claude-opus-5": (10, 50),
    "claude-opus-4-8": (10, 50),
}

# US-only inference (inference_geo "us") on Claude 4.6 and later: 1.1x on every token category.
US_GEO = 1.1
_GEO_FROM = (
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable-5",
    "claude-mythos-5",
)
WEB_SEARCH = 10 / 1000  # $ per server-side web search request


def prices_metadata() -> dict[str, Any]:
    """Price-table provenance attached to machine docs (``/api/status/machines``)."""
    return {
        "checked": CHECKED,
        "source": SOURCE,
        "openai": {
            "checked": OPENAI_CHECKED,
            "source": OPENAI_SOURCE,
        },
    }


def _model(mid: str) -> str | None:
    """Resolve exact model id or dated prefix (e.g. claude-haiku-4-5-20251001)."""
    if mid in PRICES:
        return mid
    return max(
        (k for k in PRICES if mid.startswith(k + "-") and mid[len(k) + 1 :].isdigit()),
        key=len,
        default=None,
    )


def cost(mid: str | None, u: dict[str, Any]) -> float | None:
    """US dollars for one Anthropic turn's usage at list price, or None if unpriced."""
    m = _model(mid or "")
    if not m:
        return None
    inp, w5, w1h, read, out = PRICES[m]
    cc = u.get("cache_creation") or {}
    n_in = int(u.get("input_tokens") or 0)
    n_out = int(u.get("output_tokens") or 0)
    n_read = int(u.get("cache_read_input_tokens") or 0)
    n_w5 = int(cc.get("ephemeral_5m_input_tokens") or 0)
    n_w1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
    n_w = int(u.get("cache_creation_input_tokens") or 0)
    if n_w5 + n_w1h < n_w:  # no split recorded: default 5-minute cache write
        n_w5 = n_w - n_w1h
    if m in LONG_PROMPT and n_in + n_read + n_w5 + n_w1h > LONG_PROMPT[m][0]:
        inp, w5, w1h, read, out = LONG_PROMPT[m][1]
    if u.get("speed") == "fast":
        if m not in FAST:
            return None
        k = FAST[m][0] / inp
        inp, w5, w1h, read, out = inp * k, w5 * k, w1h * k, read * k, FAST[m][1]
    usd = (n_in * inp + n_w5 * w5 + n_w1h * w1h + n_read * read + n_out * out) / 1e6
    if u.get("inference_geo") == "us" and m.startswith(_GEO_FROM):
        usd *= US_GEO
    usd += int((u.get("server_tool_use") or {}).get("web_search_requests") or 0) * WEB_SEARCH
    return usd


def openai_cost(mid: str | None, u: dict[str, Any]) -> float | None:
    """US dollars for one OpenAI/Codex turn at list price, or None if unpriced."""
    raw = mid or ""
    m = raw if raw in OPENAI_PRICES else max((k for k in OPENAI_PRICES if raw.startswith(k + "-")), key=len, default=None)
    if not m:
        return None
    if int(u.get("cache_write_input_tokens") or 0):
        # Codex totals do not identify which public cache-write duration applies.
        return None
    inp, out, cached = OPENAI_PRICES[m]
    return (
        int(u.get("input_tokens") or 0) * inp
        + int(u.get("output_tokens") or 0) * out
        + int(u.get("cache_read_input_tokens") or 0) * cached
    ) / 1e6
