"""Validate the entire host recipe before resolving credentials or touching a provider."""

from dataclasses import dataclass
from ipaddress import IPv4Address
from uuid import UUID

from .cloud import VM, allocations
from .errors import ConfigurationError
from .services import (
    AtlasService,
    bindings,
    command,
    identifier,
    require_commands,
    validate_zone,
)

COMPONENTS = (
    "applications",
    "dns-recursive",
    "dns-authoritative",
    "gameap-daemon",
    "monitoring",
)


@dataclass(frozen=True)
class Host:
    name: str
    external_id: str
    address: str
    operations: dict
    vm: VM | None = None


def managed_host(config, name):
    try:
        data = config.cloud[name]
        identity = UUID(data["uuid"])
        if (
            not identity.int
            or set(data) != {"uuid", "address", "operations"}
            or not isinstance(data["address"], str)
        ):
            raise ValueError
        return Host(
            name,
            f"{config.scope}/{identity}",
            str(IPv4Address(data["address"])),
            data["operations"],
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ConfigurationError("invalid or missing managed machine") from None


def resolve(config, action, name):
    identifier(name)
    if config.kind == "managed":
        if action not in {"create", "in", "out"}:
            raise ConfigurationError(
                "preinstalled machines have no power or deletion provider"
            )
        host = managed_host(config, name)
    else:
        vm = allocations(config.cloud).get(name)
        if not isinstance(vm, VM):
            raise ConfigurationError("invalid VM allocation")
        host = Host(
            name,
            f"{config.scope}/{vm.template.node}/{vm.vmid}",
            vm.address.split("/")[0],
            config.cloud["vms"][name].get("operations"),
            vm,
        )
    ops = host.operations
    allowed = {
        "components",
        "services",
        "on_create",
        "monitoring",
        "lifecycle",
        "dns_zone",
    }
    if not isinstance(ops, dict) or set(ops) - allowed:
        raise ConfigurationError("invalid or missing host recipe")
    components = ops.get("components", [])
    if not (
        isinstance(components, list)
        and all(component in COMPONENTS for component in components)
        and len(set(components)) == len(components)
    ):
        raise ConfigurationError("invalid provisioning components")
    dns = [c for c in components if c.startswith("dns-")]
    if len(dns) > 1:
        raise ConfigurationError("conflicting DNS roles")
    if dns:
        validate_zone(ops.get("dns_zone"))
    if "monitoring" in components or "monitoring" in ops:
        command(ops.get("monitoring"))
    if action == "delete" and host.vm and host.vm.external_scsi1:
        raise ConfigurationError("cannot delete a VM with an external volume")
    if action == "delete" and "lifecycle" not in ops:
        raise ConfigurationError("deletion requires an allocation and backup policy")
    if "lifecycle" in ops:
        if not host.vm:
            raise ConfigurationError("VM lifecycle policy on a preinstalled machine")
        command(ops.get("lifecycle"))
    services = bindings(config.atlas, host)
    goal = ops.get("on_create", "standby")
    if goal not in ("standby", "serving"):
        raise ConfigurationError("on_create must be standby or serving")
    if not services and (goal == "serving" or action in ("in", "out")):
        raise ConfigurationError("recipe has no service bindings")
    if (
        not host.vm
        and goal == "serving"
        and any(not isinstance(service, AtlasService) for service in services.values())
    ):
        raise ConfigurationError(
            "automatic admission on hardware requires an initial membership signal"
        )
    commands = {s.command for s in services.values() if isinstance(s, AtlasService)}
    if action == "create":
        commands.add("provision")
    if action in ("create", "delete") and "lifecycle" in ops:
        commands.add(ops["lifecycle"])
    if action in ("create", "in", "delete") and "monitoring" in ops:
        commands.add(ops["monitoring"])
    require_commands(config.atlas, commands)
    return host, services
