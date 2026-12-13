"""Bind provider identities and service adapters before starting a recipe."""

from dataclasses import dataclass
from ipaddress import IPv4Address
from uuid import UUID

from .cloud import VM, Template, allocation, require
from .errors import ConfigurationError
from .guests import Guest
from .proxmox import Proxmox
from .services import bindings, command, identifier, validate_zone


@dataclass(frozen=True)
class Host:
    name: str
    external_id: str
    address: str
    operations: dict


@dataclass(frozen=True, kw_only=True)
class Target:
    atlas: str
    scope: str
    api: Proxmox | None
    allocation: VM | Template | None
    guest: Guest | None
    host: Host | None
    services: dict
    service: str | None
    confirm: str | None

    @classmethod
    def bind(cls, config, api, allocation, host, services, args):
        return cls(
            atlas=config.atlas,
            scope=config.scope,
            api=api,
            allocation=allocation,
            guest=Guest(api, config.scope, allocation)
            if isinstance(allocation, VM)
            else None,
            host=host,
            services=services,
            service=getattr(args, "service", None),
            confirm=getattr(args, "confirm", None),
        )


def resolve(config, recipe, args):
    """Validate the binding and all selected adapters before any provider call."""
    if config.kind == "managed" and not recipe.managed:
        raise ConfigurationError("recipe requires a compute provider")
    if recipe.target == "cluster":
        return None, None, {}
    if recipe.target == "template":
        return allocation(config.cloud, "template", args.name), None, {}
    name = identifier(args.name)
    if config.kind == "proxmox":
        vm = allocation(config.cloud, "vm", name)
        operations = config.cloud["vms"][name].get("operations", {})
        host = Host(
            name,
            f"{config.scope}/{vm.template.node}/{vm.vmid}",
            vm.address.split("/")[0],
            operations,
        )
    else:
        vm = None
        try:
            data = config.cloud[name]
            identity = str(UUID(data["uuid"]))
            if (
                not UUID(identity).int
                or set(data) - {"uuid", "address", "operations"}
                or not isinstance(data["address"], str)
            ):
                raise ValueError
            host = Host(
                name,
                f"{config.scope}/{identity}",
                str(IPv4Address(data["address"])),
                data.get("operations", {}),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ConfigurationError("invalid or missing managed machine") from None
    ops = host.operations
    require(
        isinstance(ops, dict)
        and not set(ops) - {"components", "services", "retirement", "dns_zone"},
        "operations",
    )
    components = ops.get("components", [])
    require(
        isinstance(components, list)
        and all(
            x in ("applications", "dns-recursive", "dns-authoritative", "monitoring")
            for x in components
        )
        and len(set(components)) == len(components),
        "components",
    )
    dns_components = [c for c in components if c.startswith("dns-")]
    require(len(dns_components) <= 1, "conflicting DNS roles")
    if dns_components:
        validate_zone(ops.get("dns_zone"))
    services = bindings(config.atlas, host)
    if recipe.target == "service" and args.service not in services:
        raise ConfigurationError("select an explicitly bound service")
    if recipe.requires_services and "services" not in ops:
        raise ConfigurationError(
            "declare all service bindings before shutdown or deletion"
        )
    if recipe.target == "destructive":
        command(ops.get("retirement"))
        if args.apply or args.confirm is not None:
            try:
                scope, uid = args.confirm.rsplit("/", 1)
                if (
                    scope != host.external_id
                    or str(UUID(uid)) != uid
                    or not UUID(uid).int
                ):
                    raise ValueError
            except (ValueError, AttributeError):
                raise ConfigurationError(
                    "supply --confirm with the exact ID from the preview"
                ) from None
    return vm, host, services
