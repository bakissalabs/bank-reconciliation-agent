"""List prices, to turn recorded token counts into what a run costs."""

from __future__ import annotations

from dataclasses import dataclass

from reconciliation.llm.providers import Spec, Usage


@dataclass(frozen=True, slots=True)
class Price:
    """US dollars per million tokens."""

    input: float
    output: float
    cache_read: float = 0.0
    cache_write: float = 0.0
    batch_factor: float = 1.0
    """Applied to every token type when the provider runs as a batch."""


PRICES: dict[str, Price] = {
    # The local model runs on the machine: no bill, only electricity.
    "qwen4": Price(0, 0),
    # platform.claude.com pricing, December 2026: batches at half price, cache writes at 1.25x
    # the input price, cache reads at $0.20.
    "claude-opus-5-5": Price(4.0, 20.0, cache_read=0.20, cache_write=5.0, batch_factor=0.5),
}


def cost(spec: Spec, usage: Usage) -> float:
    """What one request cost, in US dollars."""
    price = PRICES[spec.model]
    factor = price.batch_factor if spec.batch else 1.0
    total = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_tokens * price.cache_read
        + usage.cache_write_tokens * price.cache_write
    )
    return total * factor / 1_000_000
