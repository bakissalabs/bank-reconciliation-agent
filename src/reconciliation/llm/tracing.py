"""Langfuse traces of real model calls, when `LANGFUSE_PUBLIC_KEY` is set.

Replayed answers are not traced: they cost nothing and were traced when recorded. Start the
self-hosted Langfuse with `make tracing`; `.env.example` names its local keys.
"""

from __future__ import annotations

import os

from reconciliation.llm.cases import SYSTEM_PROMPT
from reconciliation.llm.pricing import cost
from reconciliation.llm.replay import Recorded


def enabled() -> bool:
    """Tracing is on when Langfuse keys are in the environment."""
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def trace_calls(recorded: Recorded, name: str) -> None:
    """One trace per run, one generation per real model call, with tokens and cost."""
    if not enabled() or not recorded.calls:
        return
    from langfuse import get_client  # noqa: PLC0415 - loaded only when tracing is on

    client = get_client()
    spec = recorded.spec
    with client.start_as_current_observation(
        name=name,
        as_type="chain",
        metadata={"provider": spec.provider, "calls": len(recorded.calls)},
    ):
        for prompt, reply in recorded.calls:
            usage = reply.usage
            with client.start_as_current_observation(
                name="propose",
                as_type="generation",
                model=spec.model,
                model_parameters={k: str(v) for k, v in spec.params.items()},
                input=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                output=reply.text,
                usage_details={
                    "input": usage.input_tokens,
                    "output": usage.output_tokens,
                    "cache_read_input_tokens": usage.cache_read_tokens,
                    "cache_creation_input_tokens": usage.cache_write_tokens,
                },
                cost_details={"total": cost(spec, usage)},
                metadata={"seconds": reply.seconds, "batch": spec.batch},
            ):
                pass
    client.flush()
