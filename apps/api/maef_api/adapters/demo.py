"""The fake model behind `maef demo`: deterministic, offline, and it reacts to the agent it is given.

It answers the demo sums quiz (`bench/families/demo.py`). Its chance of getting a question right depends on the
system prompt it receives: a prompt that contains DEMO_SKILL_MARKER (the `careful` arm's skill) makes it more
accurate and more concise; without the marker it is sloppier and wordier. The luck of each run comes from a seeded
generator keyed on the prompt, the task and how many times this exact pair was asked before (that is the repeat),
so every run of `maef demo` gives the same numbers on every machine.

Only `maef demo` builds this adapter. A profile reaches it only by saying `api_dialect: demo`, which the ordinary API
and worker refuse, so it can never stand in for a real model by accident. It uses no network and no credential."""

import hashlib
import random
import re
from collections import Counter

from ..models import ModelSettings
from .base import Message, ModelResponse, ToolSpec

DEMO_SKILL_MARKER = "[maef-demo-skill: double-check]"
CHANCE_PLAIN, CHANCE_CAREFUL, CHANCE_LOSS_PER_NOISE = 0.55, 0.88, 0.04
_QUESTION = re.compile(r"^Q(\d+):\s*(.+)$", re.MULTILINE)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class DemoAdapter:
    def __init__(self) -> None:
        self._asked: Counter[str] = Counter()

    def converse(
        self,
        *,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_output_tokens: int,
        timeout_seconds: float,
        settings: ModelSettings | None = None,
        dropped: frozenset[str] = frozenset(),
    ) -> ModelResponse:
        task = next((m.text for m in messages if m.role == "user"), "")
        key = f"{_digest(system)}:{_digest(task)}"
        repeat = self._asked[key]
        self._asked[key] += 1
        rng = random.Random(f"maef-demo:{key}:{repeat}")  # noqa: S311  seeded generator: the demo must repeat exactly
        careful = DEMO_SKILL_MARKER in system
        questions = [(int(n), [int(x) for x in re.findall(r"\d+", expr)]) for n, expr in _QUESTION.findall(task)]
        noise = max(0, (len(questions[0][1]) - 3) if questions else 0)
        chance = (CHANCE_CAREFUL if careful else CHANCE_PLAIN) - CHANCE_LOSS_PER_NOISE * noise
        lines = []
        for n, numbers in questions:
            total = sum(numbers)
            if rng.random() >= chance:
                total += rng.choice([-1, 1]) * rng.randint(1, 12)  # a slip: close, but wrong
            lines.append(f"Q{n}: {total}")
        text = "\n".join(lines)
        if not careful:  # the plain arm talks its way through every sum
            text = "Let me work through these one at a time.\n" + text + "\nThat should be all of them."
        prompt_tokens = (len(system) + len(task)) // 4 + rng.randint(0, 12)
        thinking = rng.randint(55, 85) if careful else rng.randint(120, 190)
        output_tokens = len(text) // 4 + thinking
        return ModelResponse(
            text=text,
            tool_calls=(),
            stop_reason="end_turn",
            input_tokens=prompt_tokens,
            output_tokens=output_tokens,
            model="maef-demo-model",
            provider="maef-demo",
        )
