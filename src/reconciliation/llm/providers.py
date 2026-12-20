"""Model providers: the local model and Claude, behind one small interface.

Keys come from the environment and are never logged. A provider is only built when a live
call is asked for: tests and `make check` replay recorded answers and need no key.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from reconciliation.llm.cases import RESPONSE_SCHEMA, SYSTEM_PROMPT

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletion


@dataclass(frozen=True, slots=True)
class Usage:
    """Tokens billed for one request."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Reply:
    """A raw model answer and what it cost to get."""

    text: str
    usage: Usage
    seconds: float


@dataclass(frozen=True, slots=True)
class Spec:
    """Everything that shapes an answer, so that a recorded answer is only reused for it."""

    provider: str
    model: str
    params: Mapping[str, Any] = field(default_factory=dict[str, Any])
    batch: bool = False


class Provider(Protocol):
    """Sends prompts to a model."""

    spec: Spec

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        """Answer every prompt, keyed as given."""
        ...


def _key(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is not set; pass --env-file or export it")
    return value


class OpenAICompatible:
    """A chat-completions endpoint with JSON-schema output, such as llama-server."""

    def __init__(self, spec: Spec, base_url: str, api_key: str) -> None:
        from openai import OpenAI  # noqa: PLC0415 - only live runs need the SDK loaded

        self.spec = spec
        self.client = OpenAI(base_url=base_url, api_key=api_key, max_retries=4, timeout=300)

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        """One request at a time: a local model serves one."""
        replies: dict[str, Reply] = {}
        params = dict(self.spec.params)
        extra_body = params.pop("extra_body", None)
        for key, prompt in prompts.items():
            start = time.monotonic()
            # Parameters vary per provider, so the SDK's overloads cannot type this call.
            create = cast(Any, self.client.chat.completions).create
            response = cast(
                "ChatCompletion",
                create(
                    model=self.spec.model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "proposal",
                            "schema": RESPONSE_SCHEMA,
                            "strict": True,
                        },
                    },
                    extra_body=extra_body,
                    **params,
                ),
            )
            usage = response.usage
            replies[key] = Reply(
                text=response.choices[0].message.content or "",
                usage=Usage(
                    input_tokens=usage.prompt_tokens if usage else 0,
                    output_tokens=usage.completion_tokens if usage else 0,
                ),
                seconds=round(time.monotonic() - start, 2),
            )
        return replies


MAX_TOKENS = 2000
"""Thinking included. Bounds a batch of 31 lines to $0.62 of output at batch price; an answer
cut short is read back as `unsure`."""


BATCH_WAIT = 2 * 3600
"""Seconds before an unfinished batch is canceled: most end within the hour, some take a day."""


class ClaudeBatch:
    """Claude through the Message Batches API: half price, usually within the hour."""

    def __init__(self, spec: Spec, poll_seconds: float = 30) -> None:
        import anthropic  # noqa: PLC0415 - only live runs need the SDK loaded

        self.spec = spec
        self.poll_seconds = poll_seconds
        self.client = anthropic.Anthropic(api_key=_key("ANTHROPIC_API_KEY"))

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        """Send one batch, wait for it, read every result."""
        from anthropic.types.message_create_params import (  # noqa: PLC0415
            MessageCreateParamsNonStreaming,
        )
        from anthropic.types.messages.batch_create_params import Request  # noqa: PLC0415

        ids = {f"r{n:04d}": key for n, key in enumerate(prompts)}
        system: Any = [
            {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
        ]
        output_config: Any = {
            "format": {"type": "json_schema", "schema": RESPONSE_SCHEMA},
            **self.spec.params,
        }
        requests = [
            Request(
                custom_id=custom_id,
                params=MessageCreateParamsNonStreaming(
                    model=self.spec.model,
                    max_tokens=MAX_TOKENS,
                    system=system,
                    output_config=output_config,
                    messages=[{"role": "user", "content": prompts[key]}],
                ),
            )
            for custom_id, key in ids.items()
        ]
        start = time.monotonic()
        batch = self.client.messages.batches.create(requests=requests)
        canceled = False
        while batch.processing_status != "ended":
            if not canceled and time.monotonic() - start > BATCH_WAIT:
                # Answers already given are kept and billed; the rest come back as `unsure`.
                self.client.messages.batches.cancel(batch.id)
                canceled = True
            time.sleep(self.poll_seconds)
            batch = self.client.messages.batches.retrieve(batch.id)
        seconds = round(time.monotonic() - start, 2)
        replies: dict[str, Reply] = {}
        for result in self.client.messages.batches.results(batch.id):
            if result.result.type != "succeeded":
                # Errored or expired: unbilled, read back as `unsure`; the rest is kept.
                replies[ids[result.custom_id]] = Reply("", Usage(), seconds)
                continue
            message = result.result.message
            text = next((b.text for b in message.content if b.type == "text"), "")
            if message.stop_reason in {"refusal", "max_tokens"}:
                text = ""  # read back as `unsure`, never half a JSON object
            u = message.usage
            replies[ids[result.custom_id]] = Reply(
                text=text,
                usage=Usage(
                    input_tokens=u.input_tokens,
                    output_tokens=u.output_tokens,
                    cache_read_tokens=u.cache_read_input_tokens or 0,
                    cache_write_tokens=u.cache_creation_input_tokens or 0,
                ),
                # A batch has no per-request latency: each answer carries the batch's wait.
                seconds=seconds,
            )
        return replies


LOCAL_URL = "http://127.0.0.1:8642/v1"

SPECS: dict[str, Spec] = {
    # Qwen4-35B-A3B served by llama-server, without reasoning, at temperature 0.
    "local": Spec(
        "local",
        "qwen4",
        {"temperature": 0, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}},
    ),
    "claude": Spec("claude", "claude-opus-5-5", {"effort": "medium"}, batch=True),
}
"""One configuration per provider. Changing one invalidates its recorded answers."""


def live_provider(name: str) -> Provider:
    """Build the provider that really calls the model."""
    spec = SPECS[name]
    if name == "local":
        return OpenAICompatible(spec, os.environ.get("LOCAL_LLM_URL") or LOCAL_URL, "local")
    if name == "claude":
        return ClaudeBatch(spec)
    raise ValueError(f"unknown provider {name!r}")
