"""Recorded model answers, so that tests, `make check` and the demo run without a model or a key.

An answer is keyed by the hash of everything that shapes it: provider, model, parameters,
system prompt, schema and the prompt itself. Change any of them and the recording no longer
applies: replay fails loudly instead of scoring stale answers.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from reconciliation.llm.cases import RESPONSE_SCHEMA, SYSTEM_PROMPT
from reconciliation.llm.providers import Provider, Reply, Spec, Usage

type Mode = Literal["replay", "record", "live"]

REPLAY_DIR = Path("replays")


class MissingReplayError(LookupError):
    """Replay was asked for prompts that were never recorded."""


def request_key(spec: Spec, prompt: str) -> str:
    """A stable hash of one request."""
    shape = {
        "provider": spec.provider,
        "model": spec.model,
        "params": spec.params,
        "batch": spec.batch,
        "system": SYSTEM_PROMPT,
        "schema": RESPONSE_SCHEMA,
        "prompt": prompt,
    }
    data = json.dumps(shape, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def _load(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))["answers"]


def _reply(data: Mapping[str, Any]) -> Reply:
    return Reply(str(data["text"]), Usage(**data["usage"]), float(data["seconds"]))


class Recorded:
    """Replays recorded answers; in `record` mode, asks `live` for the missing ones and saves.

    `record` adds answers to the recording; with `prune`, it keeps only those of this call,
    so the bench, which asks every prompt at once, never keeps stale ones. `live` mode calls
    the model every time and records nothing.
    """

    def __init__(
        self,
        spec: Spec,
        mode: Mode = "replay",
        live: Callable[[], Provider] | None = None,
        directory: Path = REPLAY_DIR,
        *,
        prune: bool = False,
    ) -> None:
        self.spec = spec
        self.prune = prune
        self.mode = mode
        self.live = live
        self.path = directory / f"{spec.provider}.json"
        self.calls: list[tuple[str, Reply]] = []
        """Answers that came from a real call in this run, for tracing."""

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        """Answer from the recording, calling the model only where `mode` allows."""
        keys = {name: request_key(self.spec, prompt) for name, prompt in prompts.items()}
        stored = {} if self.mode == "live" else _load(self.path)
        missing = {name: p for name, p in prompts.items() if keys[name] not in stored}
        if missing and self.mode == "replay":
            raise MissingReplayError(
                f"{len(missing)} of {len(prompts)} prompts were never recorded for "
                f"{self.spec.provider}/{self.spec.model}; record them with --record"
            )
        if missing:
            if self.live is None:
                raise MissingReplayError(f"no live provider to answer {len(missing)} prompts")
            fresh = self.live().complete(missing)
            self.calls += [(missing[name], reply) for name, reply in fresh.items()]
            for name, reply in fresh.items():
                stored[keys[name]] = asdict(reply)
        if self.mode == "record":
            kept = set(keys.values()) if self.prune else stored.keys()
            self._save({k: stored[k] for k in kept})
        return {name: _reply(stored[keys[name]]) for name in prompts}

    def _save(self, answers: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "provider": self.spec.provider,
            "model": self.spec.model,
            "params": self.spec.params,
            "batch": self.spec.batch,
            "answers": dict(sorted(answers.items())),
        }
        text = json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
        self.path.write_text(text, encoding="utf-8")
