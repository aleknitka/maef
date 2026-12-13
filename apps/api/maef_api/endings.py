"""Terminal reasons and how a run ended.

A run ends one of three ways. An `agent` ending is the agent's own outcome: it finished, ran out of
budget, was cancelled, or produced something the harness cannot continue from. An `infrastructure`
ending is a loss: the platform failed the run (lost worker, provider outage, sandbox or artifact
store fault, internal bug) and the result says nothing about the agent. A `configuration` ending is a
deterministic rejection: the same inputs fail the same way on every attempt (a sandbox profile the runtime cannot
start, a malformed API key, a setting the provider refuses). Like a loss it says nothing about the agent and is
kept out of the score, but the experiment scheduler never retries it. Benchmarks list losses separately and keep
them out of the score; `is_loss` is true for both classes.

Every terminal reason used in code is listed here exactly once, by its base: the text before the
first `:` (`setup_error:RuntimeError` has the base `setup_error`). A test checks that the code and
this table agree.
"""

from typing import Literal

Ending = Literal["agent", "infrastructure", "configuration"]

AGENT_REASONS: frozenset[str] = frozenset(
    {
        "completed",  # succeeded
        "output_truncated",  # the model hit its output cap
        "tokens_exhausted",
        "turns_exhausted",
        "duration_exhausted",
        "cancelled_by_user",
        "malformed_response",  # tool_use stop without tool calls
        "unsupported_stop_reason",  # unsupported_stop_reason:<x>
        "invalid_decision",  # a decision model answered outside the schema
        "output_rejected",  # output_rejected:<code>, the answer could not be stored (size or limit)
        # An external harness exited 1: it ran and reported that the task failed (exit-code contract in
        # harness_run.py). The harness is a factor under test, so this counts against the arm, like a loop giving up.
        "harness_failed",
    }
)

INFRASTRUCTURE_REASONS: frozenset[str] = frozenset(
    {
        "worker_lost",  # lease expired or the worker gave up on the control plane
        "provider_error",  # model endpoint failed after the adapter's own retries
        "provider_mismatch",  # a provider-pinned call was served by a provider outside the pin's order
        "sandbox_error",
        "artifact_error",  # artifact store failed (for example ENOSPC)
        "internal_error",
        "mcp_unavailable",  # mcp_unavailable:<server>
        "credential_missing",  # credential_missing:<ENV>
        "credential_not_allowed",  # credential_not_allowed:<ENV> (worker credential allowlist)
        "mcp_manifest_mismatch",  # mcp_manifest_mismatch:<server>, lease manifest != the worker's local file
        # An external harness crashed or was stopped by the platform: any exit code but 0 and 1 (usage or bad input,
        # a signal, an out-of-memory kill) or output past the cap. harness_error:<code>. Not a verdict on the agent.
        "harness_error",
        # The worker could not create its model proxy socket (no usable temp directory, say).
        "model_proxy_unavailable",
        "api_error",  # api_error:<code>, a client could not read the run (evals)
        "eval_timeout",  # the eval runner stopped waiting for the run (evals)
    }
)

# Deterministic rejections: not scored and never retried by the experiment scheduler. Only endings whose cause is
# the same on every attempt belong here; when in doubt a reason stays infrastructure (the scheduler then retries it).
CONFIGURATION_REASONS: frozenset[str] = frozenset(
    {
        # The provider rejected a non-optional runtime.model setting.
        "setting_rejected",
        "sandbox_unavailable",  # no usable OCI runtime or sandbox profile at start (for example rootless required)
        "definition_mismatch",  # the pinned bytes did not match their digest
        "network_not_permitted",  # the agent definition asks for network it may not have
        "setup_error",  # setup_error:<Class>, the run could not be set up from its definition
        # The provider refused the credentials: HTTP 401/403 on any turn, or 400 on turn 1 with no tokens used (a
        # malformed key). Set by the model accountant (see `adapters.base.auth_failed`).
        "provider_auth_failed",
    }
)

# One line per configuration reason (by base): what is wrong and where to look. Printed when the scheduler stops.
CONFIGURATION_HINTS: dict[str, str] = {
    "sandbox_unavailable": "the sandbox profile cannot start on this runtime (see worker log / maef doctor)",
    "provider_auth_failed": "the provider refused the call (401, 403 or an early 400): check the API key and settings",
    "setting_rejected": "the provider rejected a required model setting (see the run's model.error event)",
    "definition_mismatch": "the pinned definition does not match its digest (re-pin or re-publish the agent)",
    "network_not_permitted": "the agent asks for network access this worker does not allow (see the worker's policy)",
    "setup_error": "the run could not be set up from its definition (see the worker log)",
}

TERMINAL_REASONS: dict[str, Ending] = {
    **dict.fromkeys(AGENT_REASONS, "agent"),
    **dict.fromkeys(CONFIGURATION_REASONS, "configuration"),
    **dict.fromkeys(INFRASTRUCTURE_REASONS, "infrastructure"),
}


def reason_base(reason: str) -> str:
    return reason.split(":", 1)[0]


def ending_of(reason: str | None) -> Ending | None:
    """The class of a terminal reason; None while the run has no reason. An unmapped reason is treated
    as an infrastructure loss (it was not the agent's doing and must not count against it)."""
    if not reason:
        return None
    return TERMINAL_REASONS.get(reason_base(reason), "infrastructure")


def is_loss(ending: str | None) -> bool:
    """True for an ending that says nothing about the agent: infrastructure and configuration. Both are kept
    out of scores; only the scheduler tells them apart (configuration is never retried)."""
    return ending in ("infrastructure", "configuration")
