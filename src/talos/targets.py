"""Public site hooks and the fixed preflight for host actions."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .cloud import VM
from .errors import ConfigurationError
from .proxmox import Proxmox
from .services import HAProxyBinding, Route, command, identifier, require_commands


@dataclass(frozen=True)
class VerifiedHost:
    name: str
    address: str
    machine_id: str | None
    external_id: str
    mac: str | None = None
    volumes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, kw_only=True)
class Recipe(ABC):
    """Trusted site code. Raise on failure. Talos retains the lifecycle gates."""

    routes: dict[str, Route | HAProxyBinding]
    on_create: Literal["standby", "serving"] = "standby"
    monitoring: str | None = None
    allocation: str | Callable[[str, str, str, str], dict | None] | None = None
    bootstrap: Callable[[VerifiedHost, Proxmox], None] | None = None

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
    if not isinstance(policy, Recipe) or not isinstance(policy.routes, dict):
        raise ConfigurationError("declare explicit service bindings")
    if policy.bootstrap is not None and not callable(policy.bootstrap):
        raise ConfigurationError("invalid bootstrap hook")
    if policy.monitoring is not None:
        command(policy.monitoring)
    if policy.allocation is not None:
        if not host.vm:
            raise ConfigurationError("VM allocation policy on a preinstalled machine")
        if not callable(policy.allocation):
            command(policy.allocation)
    if policy.on_create not in ("standby", "serving"):
        raise ConfigurationError("on_create must be standby or serving")
    if policy.on_create == "serving" and not policy.routes:
        raise ConfigurationError("recipe has no service bindings")
    for name, binding in policy.routes.items():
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
    if not host.vm and action not in {"create", "verify", "in", "out"}:
        raise ConfigurationError(
            "preinstalled machines have no power or deletion provider"
        )
    policy = host.recipe
    if action == "delete":
        if host.vm.external_scsi1 or any(
            d.retain or not d.volume_id for d in host.vm.data_disks
        ):
            raise ConfigurationError("cannot delete a VM with an external volume")
        if policy.allocation is None:
            raise ConfigurationError("deletion requires an allocation policy")
    if not policy.routes and action in ("in", "out"):
        raise ConfigurationError("recipe has no service bindings")
    commands = {b.command for b in policy.routes.values() if isinstance(b, Route)}
    if action in ("create", "delete") and isinstance(policy.allocation, str):
        commands.add(policy.allocation)
    if action in ("create", "verify", "in", "delete") and policy.monitoring:
        commands.add(policy.monitoring)
    require_commands(atlas, commands)
    return {name: b.bind(atlas, name, host) for name, b in policy.routes.items()}
