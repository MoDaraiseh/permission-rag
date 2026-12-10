"""List prices used to turn token usage into dollars (first-party Claude API).

USD per million tokens, (input, output). Prompt-cache writes are billed at 1.25x
the input price and cache reads at 0.1x. Update these if prices change: the
dashboard and the eval report cost computed from them, not billed amounts.
"""
from __future__ import annotations

PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = 0.1


def cost_usd(model: str | None, usage: dict | None) -> float:
    """Cost of one call from its usage block; 0 for unknown models or no usage."""
    if not model or not usage or model not in PRICES:
        return 0.0
    pin, pout = PRICES[model]
    return (usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout
            + usage.get("cache_creation_input_tokens", 0) * pin * CACHE_WRITE_MULT
            + usage.get("cache_read_input_tokens", 0) * pin * CACHE_READ_MULT) / 1e6
