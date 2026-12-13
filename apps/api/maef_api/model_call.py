"""One accounted model call: the single implementation behind the harness loop and the model proxy.

`ModelAccountant.call` does everything a call to the model owes the run, in this order: the budget check,
the `model.request` event, the adapter call (resending the turn without an optional setting the provider
rejects), the `served` and provider-pin checks, `model.response`, `usage.recorded`, the transcript record and
`model.error`. Prompts are never logged: events carry sizes and counts only.

The harness calls it directly; the proxy (`proxy.py`) calls it for every request a harness inside the sandbox
makes, so a run costs the same whichever way its model calls arrive and nothing is counted twice.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .adapters.base import (
    Message,
    ModelAdapter,
    ModelResponse,
    ToolSpec,
    auth_failed,
    model_error_reason,
    model_error_text,
)
from .guard import BudgetGuard
from .model_settings import rejected_settings, resolve
from .models import ModelEndpointProfile, ModelSettings
from .tools import spec_bytes


class SinkFailure(Exception):
    """The sink can no longer accept this run's events (lease lost, sequence broken, control
    plane unreachable). The run is abandoned: execute() re-raises it without trying to finish."""


def size_of(value: object) -> int:
    return len(json.dumps(value, default=str).encode())


def prompt_bytes_of(system: str, messages: list[Message], specs: list[ToolSpec]) -> int:
    """Bytes bound tokens. Must equal the admission estimate for the first turn."""
    total = len(system.encode()) + spec_bytes(specs)
    for m in messages:
        total += len(m.text.encode()) + sum(len(c.name.encode()) + size_of(c.arguments) for c in m.tool_calls)
    return total


def pin_miss_of(profile: ModelEndpointProfile, served) -> dict | None:
    """{expected, served} when a provider-pinned call was served by a provider not in the pin's order
    (case-insensitive, exact name); None when unpinned, matched, or no provider was reported."""
    pin = profile.provider_pin
    name = served.provider if served else None
    if pin is None or not name:
        return None
    if name.casefold() in {p.casefold() for p in pin.order}:
        return None
    return {"expected": list(pin.order), "served": name}


Status = Literal["succeeded", "failed", "cancelled"]


def stop_outcome(stop: str) -> tuple[Status, str]:
    """(run status, terminal reason) for a stop the budget guard reported."""
    return ("cancelled", "cancelled_by_user") if stop == "cancelled" else ("failed", stop)


@dataclass
class CallOutcome:
    """What one call came to. Exactly one of `response`, `stop`, `failure` is set."""

    turn: int
    response: ModelResponse | None = None
    stop: str | None = None  # the budget guard refused the call: nothing was sent
    failure: str | None = None  # the call failed: a terminal reason (provider_error, setting_rejected, ...)
    pin_miss: dict | None = None  # set with `response` when the served provider was outside the pin
    fallbacks: bool = False


@dataclass
class ModelAccountant:
    sink: Any  # a RunSink: only `append` is used
    profile: ModelEndpointProfile
    settings: ModelSettings | None
    guard: BudgetGuard
    out_cap: int
    clock: Callable[[], float] = time.monotonic
    record_transcript: bool = False
    records: list[dict] = field(default_factory=list)
    elapsed: Callable[[], float] = lambda: 0.0
    in_tokens: int = 0
    out_tokens: int = 0
    dropped: set[str] = field(default_factory=set)  # settings the provider rejected; optional ones are not resent
    # Set when a call was refused or failed: (status, reason) the run ends with.
    ended: tuple[Status, str] | None = None

    def call(
        self,
        adapter: ModelAdapter,
        system: str,
        messages: list[Message],
        specs: list[ToolSpec],
        *,
        max_output_tokens: int | None = None,
        request_extra: dict | None = None,
    ) -> CallOutcome:
        """One accounted call. `max_output_tokens` may only narrow the run's cap; `request_extra` is merged into
        the `model.request` payload (the proxy records the client parameters it ignored there)."""
        profile, settings, guard, sink, clock = self.profile, self.settings, self.guard, self.sink, self.clock
        prompt_bytes = prompt_bytes_of(system, messages, specs)
        stop = guard.check(prompt_bytes)
        turn = guard.turns + 1
        if stop:
            self.ended = stop_outcome(stop)
            return CallOutcome(turn, stop=stop)
        cap = min(self.out_cap, max_output_tokens) if max_output_tokens else self.out_cap
        sink.append(
            "model.request",
            {
                "turn": turn,
                "profile": profile.id,
                "prompt_bytes": prompt_bytes,
                "max_output_tokens": cap,
                "tools": len(specs),
                **(request_extra or {}),
            },
        )
        call_start = clock()
        response = None
        while response is None:
            settings_kw: dict[str, Any] = {"settings": settings, "dropped": frozenset(self.dropped)} if settings else {}
            try:
                response = adapter.converse(
                    system=system,
                    messages=list(messages),
                    tools=specs,
                    max_output_tokens=cap,
                    timeout_seconds=min(float(profile.timeout_seconds), guard.remaining_seconds()),
                    **settings_kw,
                )
            except SinkFailure:
                raise
            except Exception as exc:  # noqa: BLE001  # the endpoint failed after the adapter's own retries
                hits = []
                if settings:
                    status_code, text = model_error_text(exc)
                    hits = rejected_settings(resolve(profile, settings, frozenset(self.dropped)), status_code, text)
                blocking = next((h for h in hits if h.name not in settings.optional), None) if settings else None
                if hits and blocking is None:
                    # Only optional settings are named: drop them for the rest of the run, resend this turn.
                    for h in hits:
                        self.dropped.add(h.name)
                        sink.append(
                            "model.setting_dropped", {"turn": turn, "setting": h.name, "wire_name": h.wire_name}
                        )
                    continue
                if blocking is not None:
                    # A configuration fault, neither the agent's skill nor a platform loss: ends unscored.
                    sink.append(
                        "model.error",
                        {
                            "turn": turn,
                            "code": "setting_rejected",
                            "setting": blocking.name,
                            "wire_name": blocking.wire_name,
                        },
                    )
                    return self._fail(turn, "setting_rejected")
                # Not the agent's doing. The detail is the class and HTTP status only.
                sink.append("model.error", {"turn": turn, "code": model_error_reason(exc)})
                if auth_failed(exc, turn=turn, tokens_used=self.in_tokens + self.out_tokens):
                    return self._fail(turn, "provider_auth_failed")  # a configuration ending: retrying cannot help
                return self._fail(turn, "provider_error")  # an infrastructure loss
        latency_ms = int((clock() - call_start) * 1000)
        guard.record(response.input_tokens, response.output_tokens)
        self.in_tokens += response.input_tokens
        self.out_tokens += response.output_tokens
        ids = {
            k: v
            for k, v in (
                ("provider", response.provider),
                ("response_id", response.response_id),
                ("model", response.model),
            )
            if v is not None
        }
        # All four keys when anything was reported (null = not reported); omitted when nothing was.
        served = response.served.model_dump() if response.served and response.served.reported() else {}
        pin_miss = pin_miss_of(profile, response.served)
        fallbacks = bool(profile.provider_pin and profile.provider_pin.allow_fallbacks)
        sink.append(
            "model.response",
            {
                "turn": turn,
                "stop_reason": response.stop_reason,
                "tool_calls": len(response.tool_calls),
                "latency_ms": latency_ms,
                **ids,
                **({"served": served} if served else {}),
                # A fallback pin lets the router use other providers: noted, never a failure.
                **({"provider_pin_warning": pin_miss} if pin_miss and fallbacks else {}),
            },
        )
        sink.append(
            "usage.recorded",
            {
                "turn": turn,
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "total_tokens": response.input_tokens + response.output_tokens,
                "cache_read_tokens": response.cache_read_tokens,
                "cache_write_tokens": response.cache_write_tokens,
                "reasoning_tokens": response.reasoning_tokens,
                **({"cost_usd": response.cost_usd} if response.cost_usd is not None else {}),
            },
        )
        if self.record_transcript:
            self.records.append(
                {
                    "type": "assistant",
                    "turn": turn,
                    "t": self.elapsed(),
                    "latency_ms": latency_ms,
                    "stop_reason": response.stop_reason,
                    "text": response.text,
                    "reasoning": response.reasoning,
                    "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in response.tool_calls],
                    "usage": {
                        "input_tokens": response.input_tokens,
                        "output_tokens": response.output_tokens,
                        "cache_read_tokens": response.cache_read_tokens,
                        "cache_write_tokens": response.cache_write_tokens,
                        "reasoning_tokens": response.reasoning_tokens,
                        "cost_usd": response.cost_usd,
                    },
                    "provider": response.provider,
                    "response_id": response.response_id,
                    "model": response.model,
                    **({"served": served} if served else {}),
                }
            )
        if pin_miss and not fallbacks:
            # Served outside the pin: an infrastructure loss (not scored), with what was expected and served.
            sink.append("model.error", {"turn": turn, "code": "provider_mismatch", **pin_miss})
            self.ended = ("failed", "provider_mismatch")
            return CallOutcome(turn, response=response, failure="provider_mismatch", pin_miss=pin_miss)
        return CallOutcome(turn, response=response, pin_miss=pin_miss, fallbacks=fallbacks)

    def _fail(self, turn: int, code: str) -> CallOutcome:
        self.ended = ("failed", code)
        return CallOutcome(turn, failure=code)
