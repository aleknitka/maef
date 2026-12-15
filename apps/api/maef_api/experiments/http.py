"""`HttpBackend`: the scheduler's backend over the public API (`MaefClient`), so `maef experiment run` drives an
experiment from the client. The server holds all state; if this process dies, `--resume` builds a new scheduler
on the same experiment."""

from typing import Any

import yaml

from ..client import MaefClient, MaefClientError
from ..ledger import Spend
from ..models import (
    BudgetOverride,
    ExperimentRecord,
    ExperimentSlot,
    ModelEndpointProfile,
    RunRecord,
    SlotKey,
    Variant,
)
from .run import SchedulerError, SubmitRefused
from .spec import ExperimentSpec


def _overlay_json(overrides: Variant | None) -> dict | None:
    """The overlay as the wire carries it: only the fields the author set (nulls that unset a field included)."""
    return overrides.model_dump(mode="json", exclude_unset=True) if overrides is not None else None


class HttpBackend:
    def __init__(self, client: MaefClient, no_lock: bool = False):
        self.client = client
        self.no_lock = no_lock

    def _detail(self, experiment_id: str) -> dict:
        try:
            return self.client.experiment_get(experiment_id)
        except MaefClientError as exc:
            if exc.status == 404:
                raise SchedulerError("experiment_unknown", f"Unknown experiment: {experiment_id}") from exc
            raise

    def experiment(self, experiment_id: str) -> ExperimentRecord:
        return ExperimentRecord.model_validate(self._detail(experiment_id))

    def slots(self, experiment_id: str) -> list[ExperimentSlot]:
        return [ExperimentSlot.model_validate(s) for s in self._detail(experiment_id)["slots"]]

    def spec(self, experiment_id: str) -> ExperimentSpec:
        try:
            text = self.client.experiment_spec(experiment_id)
        except MaefClientError as exc:
            if exc.status == 404:
                raise SchedulerError("experiment_unknown", f"Unknown experiment: {experiment_id}") from exc
            raise
        return ExperimentSpec.model_validate(yaml.safe_load(text))

    def set_status(self, experiment_id: str, status: str, reason: str | None = None) -> None:
        self.client.experiment_set_status(experiment_id, status, reason)

    def add_attempt(self, key: SlotKey) -> int:
        return int(self.client.experiment_add_attempt(key.model_dump())["attempt"])

    def abandon(self, key: SlotKey) -> None:
        self.client.experiment_abandon(key.model_dump())

    def submit(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        slot: SlotKey,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> str:
        lock: dict[str, Any] = {"no_lock": True} if self.no_lock else {}
        try:
            created = self.client.submit(
                agent_ref,
                instruction,
                budget.model_dump(exclude_none=True) if budget else None,
                agent_revision=revision,
                experiment=slot.model_dump(),
                overrides=_overlay_json(overrides),
                **lock,
            )
        except MaefClientError as exc:
            if exc.status == 409:  # an admission refusal (slot_taken, experiment_closed, insufficient_budget, ...)
                raise SubmitRefused(exc.code, exc.message) from exc
            raise
        return created["run_id"]

    def run(self, run_id: str) -> RunRecord | None:
        try:
            return RunRecord.model_validate(self.client.get_run(run_id))
        except MaefClientError as exc:
            if exc.status == 404:
                return None
            raise

    def arm_profiles(self, experiment_id: str) -> dict[str, ModelEndpointProfile]:
        try:
            arms = self.client.experiment_arms(experiment_id)
        except MaefClientError as exc:
            if exc.status == 409:
                raise SchedulerError(exc.code, exc.message) from exc
            raise
        return {name: ModelEndpointProfile.model_validate(p) for name, p in arms.items()}

    def reservation(
        self,
        agent_ref: str,
        instruction: str,
        budget: BudgetOverride | None,
        overrides: Variant | None = None,
        revision: str | None = None,
    ) -> int:
        preview = self.client.preview(
            agent_ref,
            instruction,
            budget.model_dump(exclude_none=True) if budget else None,
            overrides=_overlay_json(overrides),
            agent_revision=revision,
        )
        return int(preview["reserved_tokens"])

    def spend(self, experiment_id: str) -> Spend:
        s = self.client.experiment_spend(experiment_id)
        return Spend(
            spent_usd=s["spent_usd"],
            reserved_tokens_in_flight=s["reserved_tokens_in_flight"],
            reserved_by_arm=s["reserved_by_arm"],
            tokens_by_arm=s["tokens_by_arm"],
            reported_runs=s["reported_runs"],
        )

    def set_ceiling(self, experiment_id: str, usd: float | None) -> None:
        self.client.experiment_set_ceiling(experiment_id, usd)
