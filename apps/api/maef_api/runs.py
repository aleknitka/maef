"""The run interface used by HTTP (and later the CLI): preview, submit, inspect, recover.

Runs admits and queues; it never executes. A worker claims the queued run (see worker.py)."""

import time
from collections.abc import Callable
from typing import Any

from . import lockfile
from .adapters.decision import DecisionRequest, DecisionRunRequest
from .definitions import Definitions, PinnedDefinition, PinRefused, ResolveError, TaskSuitePin, VariantRefused
from .leases import DecisionTask
from .ledger import AdmissionError, AlreadyTerminal, Ledger, UnknownRun, worst_case_tokens
from .mcp import ADMISSION_ALLOWANCE_BYTES
from .models import (
    DECISION_DIALECTS,
    SUPPORTED_DIALECTS,
    AgentDefinition,
    Budget,
    BudgetOverride,
    ExecutionEvent,
    RunDetail,
    RunPreview,
    RunRecord,
    RunRequest,
    Variant,
)
from .tools import builtin_specs, spec_bytes
from .variants import VariantError, apply_overrides, apply_variant, split_ref


class RunsError(Exception):
    """Base for errors a caller can act on; the transport decides how to present them."""


class ExecutionDisabled(RunsError):
    pass


class AgentNotFound(RunsError):
    pass


class DefinitionConflict(RunsError):
    """The definition cannot be pinned (missing file, outside the agent directory, no profile)."""


class UnknownVariant(RunsError):
    """`agent@variant` names a variant the agent does not declare."""

    def __init__(self, code: str, message: str, known: list[str]):
        super().__init__(message)
        self.code = code
        self.message = message
        self.known = known


class InvalidVariant(RunsError):
    """The variant is malformed, invalid, or would widen the base agent."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _variant_error(exc: VariantError | VariantRefused) -> RunsError:
    if exc.code == "unknown_variant":
        return UnknownVariant(exc.code, str(exc), exc.known)
    return InvalidVariant(exc.code, str(exc))


class LockRefused(RunsError):
    """The agent declares components and maef.lock does not cover it (`lock_missing`, `lock_stale`): run `maef lock`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class UnsupportedDialect(RunsError):
    pass


class ProfileNotFound(RunsError):
    pass


class NotADecisionProfile(RunsError):
    pass


class RunNotFound(RunsError):
    pass


class RunAlreadyTerminal(RunsError):
    pass


class AdmissionRejected(RunsError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


DEFAULT_DECISION_TOKENS = 50_000
DECISION_ALLOWANCE_BYTES = 1024


def effective_budget(ceiling: Budget, requested: BudgetOverride | Budget | None) -> Budget:
    """A request may only tighten the agent's budget, never raise it; omitted fields keep the ceiling."""
    if requested is None:
        return ceiling

    def tighten(name: str) -> int:
        value = getattr(requested, name)
        return getattr(ceiling, name) if value is None else min(getattr(ceiling, name), value)

    return Budget(
        max_tokens=tighten("max_tokens"),
        max_duration_seconds=tighten("max_duration_seconds"),
        max_turns=tighten("max_turns"),
    )


def _prompt_bytes(pinned, instruction: str, specs) -> int:
    # MCP tool specs are unknown until the servers run: a fixed allowance per server stands in.
    return (
        len(pinned.system_prompt().encode())
        + len(instruction.encode())
        + spec_bytes(specs)
        + ADMISSION_ALLOWANCE_BYTES * len(pinned.mcp_servers)
    )


class Runs:
    def __init__(
        self,
        definitions: Definitions,
        ledger: Ledger,
        *,
        execution_enabled: Callable[[], bool],
        allow_dirty: Callable[[], bool],
        allow_unlocked: Callable[[], bool] = lockfile.unlocked_by_env,
        supported_dialects: tuple[str, ...] = SUPPORTED_DIALECTS,
        clock: Callable[[], float] = time.time,
    ):
        self.definitions = definitions
        self.ledger = ledger
        self._supported_dialects = supported_dialects
        self._clock = clock
        self._execution_enabled = execution_enabled
        self._allow_dirty = allow_dirty
        self._allow_unlocked = allow_unlocked

    def _agent(self, ref: str, overrides: Variant | None = None) -> tuple[AgentDefinition, str | None]:
        """The effective definition for `agent` or `agent@variant` (and an inline overlay), and the variant name."""
        try:
            agent_id, variant = split_ref(ref)
        except VariantError as exc:
            raise _variant_error(exc) from None
        agent = self.definitions.agents.get_agent(agent_id)
        if agent is None:
            raise AgentNotFound(agent_id)
        try:
            return apply_overrides(apply_variant(agent, variant), overrides), variant
        except VariantError as exc:
            raise _variant_error(exc) from None

    def preview(self, req: RunRequest) -> RunPreview:
        agent, variant = self._agent(req.agent_id, req.overrides)
        budget = effective_budget(agent.budget, req.budget)
        try:
            reserved = self.reservation(req.agent_id, req.instruction, req.budget, req.overrides, req.agent_revision)
        except (ResolveError, ValueError):
            # A definition that cannot be pinned here (no model profile on this host, say) still previews:
            # the budget's token cap is the most admission could ever reserve.
            reserved = budget.max_tokens
        return RunPreview(
            agent_id=agent.id,
            variant=variant,
            instruction=req.instruction,
            effective_budget=budget,
            model_profile=agent.runtime.model_profile,
            sandbox_profile=agent.runtime.sandbox_profile,
            skills=agent.skills,
            mcp_servers=agent.mcp_servers,
            reserved_tokens=reserved,
        )

    def submit(self, req: RunRequest) -> RunRecord:
        """Admit a run and queue it for a worker; returns the queued run."""
        if not self._execution_enabled():
            raise ExecutionDisabled("Execution disabled. Set MAEF_EXECUTION_ENABLED=1 or use /api/v1/runs/preview.")
        if req.agent_revision is None:
            self._agent(req.agent_id, req.overrides)  # unknown agent: 404 before pinning
        try:
            pinned = self._pin(req)
        except VariantRefused as exc:
            raise _variant_error(exc) from None
        except PinRefused as exc:
            raise LockRefused(exc.code, f"{exc}; run `maef lock`") from None
        except ResolveError as exc:
            raise DefinitionConflict(str(exc)) from exc
        pinned = self._with_task_suite(pinned, req)
        agent = pinned.agent
        if pinned.profile.api_dialect not in self._supported_dialects:
            raise UnsupportedDialect(f"No adapter for dialect {pinned.profile.api_dialect}")
        try:
            specs = builtin_specs(pinned.agent.tools)
        except ValueError as exc:
            raise DefinitionConflict(str(exc)) from exc
        budget = effective_budget(agent.budget, req.budget)
        try:
            run_id = self.ledger.admit(
                pinned,
                budget,
                # MCP tool specs are unknown until the servers run: a fixed allowance per server stands in.
                prompt_bytes=_prompt_bytes(pinned, req.instruction, specs),
                instruction=req.instruction,
                allow_dirty=self._allow_dirty(),
                slot=req.experiment,
            )
        except AdmissionError as exc:
            raise AdmissionRejected(exc.code, str(exc)) from exc
        record = self.ledger.get(run_id)
        if record is None:  # the run was admitted just above
            raise RunNotFound(run_id)
        return RunRecord.model_validate(record.model_dump(exclude={"events"}))

    def _pin(self, req: RunRequest) -> PinnedDefinition:
        """The definition the run is admitted with; `overrides` is passed only when there is one. An agent that
        declares components is pinned to the digests in maef.lock (A.2), or refused with LockRefused; `no_lock`
        (or MAEF_NO_LOCK=1) skips that and the manifest records it."""
        if req.agent_revision is None:
            unlocked = req.no_lock or self._allow_unlocked()
            try:
                pins = None if unlocked else lockfile.enforce(self.definitions, req.agent_id)
            except lockfile.LockError as exc:
                raise LockRefused(exc.code, exc.message) from None
            if unlocked or pins is not None:
                pinned = self._resolve(req, pins)
                if unlocked and pinned.components:
                    pinned = pinned.model_copy(update={"unlocked": True})
                return pinned
        if req.overrides is not None:
            return self.definitions.resolve(req.agent_id, req.agent_revision, overrides=req.overrides)
        if req.agent_revision is not None:
            return self.definitions.resolve(req.agent_id, req.agent_revision)
        return self.definitions.resolve(req.agent_id)

    def _with_task_suite(self, pinned: PinnedDefinition, req: RunRequest) -> PinnedDefinition:
        """An experiment run on a task suite from files records the suite's digest (B.1). The server reads the suite
        from its own project, so the digest is the one of the files it holds, not a client's claim."""
        if req.experiment is None:
            return pinned
        import yaml

        from .bench.suites import suite_ref

        try:
            raw = self.ledger.experiment_spec(req.experiment.experiment_id)
            family = yaml.safe_load(raw.decode("utf-8"))["task"]["family"] if raw else None
            ref = suite_ref(family, self.definitions.repo_root) if isinstance(family, str) else None
        except (yaml.YAMLError, UnicodeDecodeError, KeyError, TypeError, OSError):
            return pinned
        return pinned if ref is None else pinned.model_copy(update={"task_suite": TaskSuitePin(**ref)})

    def _resolve(self, req: RunRequest, pins: dict[str, str] | None) -> PinnedDefinition:
        if req.overrides is not None:
            return self.definitions.resolve(req.agent_id, overrides=req.overrides, pins=pins)
        return self.definitions.resolve(req.agent_id, pins=pins)

    def reservation(
        self,
        agent_id: str,
        instruction: str,
        override: BudgetOverride | None,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> int:
        """The tokens `submit` would reserve for this run (the worst-case bound capped by the budget), without
        admitting anything. Raises ResolveError for an agent that cannot be pinned."""
        # `overrides` is passed only when there is one, so a resolver that predates overlays keeps working.
        extra: dict[str, Any] = {} if revision is None else {"revision": revision}
        pinned = (
            self.definitions.resolve(agent_id, **extra)
            if overrides is None
            else self.definitions.resolve(agent_id, overrides=overrides, **extra)
        )
        budget = effective_budget(pinned.agent.budget, override)
        bound = worst_case_tokens(
            budget,
            pinned.profile.max_output_tokens,
            _prompt_bytes(pinned, instruction, builtin_specs(pinned.agent.tools)),
        )
        return min(budget.max_tokens, bound)

    def submit_decision(self, req: DecisionRunRequest) -> RunRecord:
        """Admit a decision run against the same token ledger and queue it for a worker.
        Reservation: min(max_tokens or DEFAULT_DECISION_TOKENS, request bytes + 1024); bytes bound input tokens."""
        if not self._execution_enabled():
            raise ExecutionDisabled("Execution disabled. Set MAEF_EXECUTION_ENABLED=1.")
        try:
            profile, data, digest = self.definitions.resolve_profile(req.profile_id)
        except ResolveError as exc:
            if "not found" in str(exc):
                raise ProfileNotFound(req.profile_id) from None
            raise DefinitionConflict(str(exc)) from exc
        if profile.api_dialect not in DECISION_DIALECTS:
            raise NotADecisionProfile(f"Profile {profile.id} is not a decision model profile")
        request = DecisionRequest(state=req.state, questions=req.questions)
        reserve = min(req.max_tokens or DEFAULT_DECISION_TOKENS, request.request_bytes() + DECISION_ALLOWANCE_BYTES)
        task = DecisionTask(request=request, profile=profile, profile_bytes=data, profile_digest=digest)
        try:
            run_id = self.ledger.admit_decision(
                task, reserve=reserve, max_duration_seconds=profile.timeout_seconds * (profile.max_retries + 1)
            )
        except AdmissionError as exc:
            raise AdmissionRejected(exc.code, str(exc)) from exc
        record = self.ledger.get(run_id)
        if record is None:  # the run was admitted just above
            raise RunNotFound(run_id)
        return RunRecord.model_validate(record.model_dump(exclude={"events"}))

    def get(self, run_id: str) -> RunDetail | None:
        return self.ledger.get(run_id)

    def status(self, run_id: str) -> str | None:
        return self.ledger.status(run_id)

    def events_after(self, run_id: str, after_seq: int, limit: int = 500) -> list[ExecutionEvent]:
        return self.ledger.events_after(run_id, after_seq, limit)

    def cancel(self, run_id: str) -> str:
        """ "cancelled" (queued run settled now) or "requested" (a worker will stop it)."""
        try:
            return self.ledger.request_cancel(run_id)
        except UnknownRun:
            raise RunNotFound(run_id) from None
        except AlreadyTerminal:
            raise RunAlreadyTerminal(run_id) from None

    def list(self, filters=None, *, limit: int | None = None, offset: int = 0) -> list[RunRecord]:
        return self.ledger.list(filters, limit=limit, offset=offset)

    def recover(self) -> int:
        """Fail runs whose lease lapsed (fail closed). Queued runs stay queued. Called at startup
        and periodically."""
        return self.ledger.expire_leases(self._clock())
