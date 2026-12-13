"""The harness registry (H.2): which loops can run an agent, and the options each accepts.

`runtime.harness` names an entry here. `maef` is the built-in loop and runs in the worker; every other entry is a
container image whose entry point reads `/maef/run.json`, reaches the model only through the worker's model proxy
and writes its results to `/workspace/out/` (see harness_run.py for the contract and the exit codes).

An entry records what a run's manifest needs: the image (pinned by digest for anything shipped), the framework and
its version, and a small typed options model. `harness_options` that do not validate against it, an unknown
harness name and MCP servers on a harness that cannot reach them (H.5) are refused when a definition is loaded,
linted or turned into a variant.

This module imports nothing from the rest of MAEF, so models.py can use it.
"""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

DEFAULT_HARNESS = "maef"


class NoOptions(BaseModel):
    """The maef harness takes no options: its behaviour is the agent definition itself."""

    model_config = ConfigDict(extra="forbid")


class StubOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Cut the reply to this many characters before it is written to output.md.
    max_chars: int | None = Field(default=None, ge=1, le=1_000_000)


@dataclass(frozen=True)
class HarnessEntry:
    name: str
    image: str | None  # None: the built-in loop, no container
    framework: str
    framework_version: str | None
    options: type[BaseModel]
    command: tuple[str, ...] = ()  # the entry point, run inside the container
    supports_mcp: bool = False  # MCP servers reach an external harness in H.5

    @property
    def external(self) -> bool:
        return self.image is not None


# The stub's image is built locally (`harnesses/stub/Containerfile`) and is not pinned by digest, so a worker needs
# MAEF_ALLOW_UNPINNED_IMAGES=1 to run it, the same rule as any other unpinned image. Shipped framework images (H.3, H.4)
# are pinned by digest.
STUB_IMAGE = "localhost/maef-harness-stub:local"

_ENTRIES = (
    HarnessEntry("maef", None, "maef", None, NoOptions, supports_mcp=True),
    HarnessEntry(
        "stub", STUB_IMAGE, "python-stdlib", "1", StubOptions, command=("python", "/opt/maef-harness/entry.py")
    ),
)
REGISTRY: dict[str, HarnessEntry] = {e.name: e for e in _ENTRIES}


def get(name: str) -> HarnessEntry | None:
    return REGISTRY.get(name)


def problems(harness: str, options: dict[str, Any], mcp_servers: list[str] | None = None) -> list[str]:
    """Why `runtime.harness` and `runtime.harness_options` cannot be used; empty when fine."""
    entry = REGISTRY.get(harness)
    if entry is None:
        return [f"unknown harness {harness!r}; known: {', '.join(sorted(REGISTRY))}"]
    out = []
    try:
        entry.options.model_validate(options)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"])
            out.append(f"harness_options for {harness}: {loc + ': ' if loc else ''}{err['msg']}")
    if mcp_servers and not entry.supports_mcp:
        out.append(f"harness {harness} cannot use mcp_servers yet")
    return out
