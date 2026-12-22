"""Ordered host operations. Site steps may surround, but never replace, safety gates."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import ConfigurationError

if TYPE_CHECKING:
    from .targets import Target

type Steps = tuple[str | Callable[["Target"], None], ...]


@dataclass(frozen=True, kw_only=True)
class Lifecycle:
    create: Steps = ("prepare", "apply", "monitor", "initial_admission")
    service_in: Steps = ("admit",)
    service_out: Steps = ("withdraw", "drain")
    delete: Steps = ("service_out", "shutdown", "delete_vm", "release")

    def __post_init__(self):
        for action in ("create", "service_in", "service_out", "delete"):
            steps = getattr(self, action)
            if not isinstance(steps, tuple) or tuple(
                step for step in steps if not callable(step)
            ) != getattr(Lifecycle, action):
                raise ConfigurationError(f"keep required {action} steps in order")
