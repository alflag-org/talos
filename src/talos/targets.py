"""Public site hooks and the fixed preflight for host actions."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .cloud import VM
from .errors import ConfigurationError
from .services import HAProxyBinding, Route, command, identifier, require_commands


@dataclass(frozen=True)
class VerifiedHost:
    name: str
    address: str
    machine_id: str


@dataclass(frozen=True, kw_only=True)
class Recipe(ABC):
    """Trusted site code. Raise on failure. Talos retains the lifecycle gates."""

    services: dict[str, Route | HAProxyBinding]
    on_create: Literal["standby", "serving"] = "standby"
    monitoring: str | None = None
    lifecycle: str | Callable[[str, str, str, str], dict | None] | None = None

    @abstractmethod
    def configure(self, host: VerifiedHost) -> None:
        """Converge the verified machine without changing its membership."""

    def verify(self, host: VerifiedHost) -> None:
        """Optional application checks after convergence and before explicit admission."""
        return None


@dataclass(frozen=True)
class Machine:
    name: str
    address: str
    uuid: str


@dataclass(frozen=True)
class Host:
    machine: VM | Machine
    recipe: Recipe


@dataclass(frozen=True)
class Target:
    name: str
    external_id: str
    address: str
    recipe: Recipe
    vm: VM | None = None


def validate_recipe(host):
    policy = host.recipe
    if not isinstance(policy, Recipe) or not isinstance(policy.services, dict):
        raise ConfigurationError("declare explicit service bindings")
    if policy.monitoring is not None:
        command(policy.monitoring)
    if policy.lifecycle is not None:
        if not host.vm:
            raise ConfigurationError("VM lifecycle policy on a preinstalled machine")
        if not callable(policy.lifecycle):
            command(policy.lifecycle)
    if policy.on_create not in ("standby", "serving"):
        raise ConfigurationError("on_create must be standby or serving")
    if policy.on_create == "serving" and not policy.services:
        raise ConfigurationError("recipe has no service bindings")
    for name, binding in policy.services.items():
        identifier(name)
        if isinstance(binding, Route):
            command(binding.command)
        elif isinstance(binding, HAProxyBinding):
            if not host.vm and policy.on_create == "serving":
                raise ConfigurationError(
                    "hardware admission needs an initial membership signal"
                )
            binding.bind(None, name, host)
        else:
            raise ConfigurationError("invalid service binding")


def resolve(atlas, host, action):
    if not host.vm and action not in {"create", "in", "out"}:
        raise ConfigurationError(
            "preinstalled machines have no power or deletion provider"
        )
    policy = host.recipe
    if action == "delete":
        if host.vm.external_scsi1:
            raise ConfigurationError("cannot delete a VM with an external volume")
        if policy.lifecycle is None:
            raise ConfigurationError("deletion requires an allocation policy")
    if not policy.services and action in ("in", "out"):
        raise ConfigurationError("recipe has no service bindings")
    commands = {b.command for b in policy.services.values() if isinstance(b, Route)}
    if action in ("create", "delete") and isinstance(policy.lifecycle, str):
        commands.add(policy.lifecycle)
    if action in ("create", "in", "delete") and policy.monitoring:
        commands.add(policy.monitoring)
    require_commands(atlas, commands)
    return {name: b.bind(atlas, name, host) for name, b in policy.services.items()}
