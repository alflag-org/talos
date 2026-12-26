"""Validate Python definitions before requesting credentials or contacting providers."""

from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from .cloud import Template, label, number, require, validate_template, validate_vm
from .container_images import ContainerTemplate
from .containers import Container, RegisteredContainer
from .errors import ConfigurationError, check
from .guests import Guest
from .targets import Host, Machine, Recipe, Target, validate_recipe


@dataclass(frozen=True, kw_only=True)
class ProxmoxProvider:
    alias: str
    cluster: str
    url: str
    tls_server_name: str | None = None
    templates: tuple[Template, ...] = ()
    containers: tuple[Container | RegisteredContainer, ...] = ()
    container_images: tuple[ContainerTemplate, ...] = ()
    container_allocation: Callable | None = None
    container_recipes: dict[str, Recipe] = field(default_factory=dict)
    hosts: tuple[Host, ...] = ()

    @property
    def scope(self):
        return self.cluster

    def bind(self, host, api):
        return Guest(api(self.alias), self, host.vm)


@dataclass(frozen=True, kw_only=True)
class ManagedProvider:
    alias: str
    hosts: tuple[Host, ...]

    @property
    def scope(self):
        return self.alias

    def bind(self, host, api):
        return Preinstalled(host.external_id)


@dataclass(frozen=True)
class Preinstalled:
    external_id: str

    def prepare(self, run, *, enroll, before_clone):
        """The site supplies an existing machine and verifies its UUID during apply."""

    def identity(self, *, running=False, expected=None):
        return self.external_id

    def initial_admission(self, expected, routes):
        # Only the routing authority can distinguish a fresh member from maintenance.
        states = [route.state() for route in routes]
        if any(not state.active and state.initial is False for state in states):
            return False
        check(
            all(state.active or state.initial for state in states),
            "initial membership is unknown, use host-ctl in",
        )
        return True

    def finish_admission(self, run, expected):
        """The routing authority records admission and withdrawal directly."""


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ConfigurationError("configuration requires a non-empty string")
    return value.strip()


def _url(value):
    value = _text(value)
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or parsed.port == 0
        ):
            raise ValueError
    except ValueError:
        raise ConfigurationError(
            "API URL must be an HTTPS origin without credentials"
        ) from None
    return value.rstrip("/")


def _validate_provider(provider):
    label(provider.alias, "provider", r"[a-z][a-z0-9-]{0,62}")
    if isinstance(provider, ManagedProvider):
        return
    require(isinstance(provider, ProxmoxProvider), "provider")
    require(_url(provider.url) == provider.url.rstrip("/"), "url")
    require(_text(provider.cluster) == provider.cluster, "cluster")
    if provider.tls_server_name is not None:
        label(
            provider.tls_server_name,
            "TLS server name",
            r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?",
        )
    require(isinstance(provider.templates, tuple), "templates")
    for image in provider.templates:
        validate_template(image)
    require(
        isinstance(provider.containers, tuple)
        and all(
            isinstance(c, (Container, RegisteredContainer)) for c in provider.containers
        ),
        "containers",
    )
    require(
        isinstance(provider.container_images, tuple)
        and all(isinstance(i, ContainerTemplate) for i in provider.container_images),
        "container images",
    )
    require(
        isinstance(provider.container_recipes, dict)
        and provider.container_recipes.keys()
        <= {c.name for c in provider.containers if c.mac and c.image},
        "managed container recipes",
    )
    for ct in provider.containers:
        if ct.name in provider.container_recipes:
            host = container_target(provider, ct)
            validate_recipe(host)
            require(host.recipe.on_create == "standby", "container initial admission")
        if ct.image:
            require(
                any(
                    (i.name, i.node, i.storage)
                    == (ct.image, ct.node, ct.template_storage)
                    for i in provider.container_images
                ),
                "container image placement",
            )
        if ct.mac:
            require(callable(provider.container_allocation), "container allocation")
    resources = (
        *provider.containers,
        *provider.templates,
        *(h.machine for h in provider.hosts),
    )
    for item in resources:
        label(item.name, "name", r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
        number(item.vmid, 100, 999999999, "vmid")
    require(len({item.vmid for item in resources}) == len(resources), "duplicate VMID")
    require(
        len({item.name for item in (*resources, *provider.container_images)})
        == len(resources) + len(provider.container_images),
        "duplicate name",
    )


def container_target(provider, ct):
    return Target(
        ct.name,
        f"{provider.scope}/{ct.node}/{ct.vmid}",
        ct.address.split("/")[0],
        provider.container_recipes[ct.name],
    )


class Infrastructure:
    """An in-memory snapshot of a site's reviewed placements and recipes."""

    def __init__(self, providers, *, atlas, secrets):
        self.providers = {}
        self._hosts = {}
        self.containers = {}
        self.atlas = str(atlas)
        self.secrets = secrets
        require(Path(self.atlas).is_absolute(), "Atlas executable")
        try:
            self._register(providers)
        except ConfigurationError:
            raise
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ConfigurationError("invalid infrastructure definition") from None

    def _register(self, providers):
        scopes, addresses, identities, macs = set(), set(), set(), set()
        generations = {}
        for provider in providers:
            _validate_provider(provider)
            require(
                provider.alias not in self.providers and provider.scope not in scopes,
                "duplicate provider or scope",
            )
            if isinstance(provider, ProxmoxProvider):
                for ct in provider.containers:
                    ip = ct.address.split("/")[0]
                    require(
                        ct.name not in self.containers and ct.name not in self._hosts,
                        "duplicate host",
                    )
                    require(ip not in addresses, "duplicate address")
                    addresses.add(ip)
                    if ct.mac:
                        require(ct.mac not in macs, "duplicate MAC")
                        macs.add(ct.mac)
                    self.containers[ct.name] = provider, ct
                for image in (*provider.templates, *provider.container_images):
                    generation = (
                        image.release,
                        image.build,
                        image.sha256,
                        getattr(image, "recipe_sha256", None),
                    )
                    require(
                        generations.setdefault(image.name, generation) == generation,
                        "one image name must identify one generation",
                    )
            scopes.add(provider.scope)
            self.providers[provider.alias] = provider
            require(isinstance(provider.hosts, tuple), "hosts")
            for host in provider.hosts:
                machine = host.machine
                name = label(machine.name, "host", r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
                require(
                    name not in self._hosts and name not in self.containers,
                    "duplicate host",
                )
                if isinstance(provider, ManagedProvider):
                    require(isinstance(machine, Machine), "physical machine")
                    require(
                        host.recipe.bootstrap is None,
                        "guest bootstrap requires Proxmox",
                    )
                    uid = UUID(machine.uuid)
                    require(uid.int and uid not in identities, "physical UUID")
                    identities.add(uid)
                    require(
                        str(IPv4Address(machine.address)) == machine.address, "address"
                    )
                    target = Target(
                        name, f"{provider.scope}/{uid}", machine.address, host.recipe
                    )
                else:
                    validate_vm(machine, provider.templates)
                    if machine.mac:
                        require(machine.mac not in macs, "duplicate MAC")
                        macs.add(machine.mac)
                    target = Target(
                        name,
                        f"{provider.scope}/{machine.template.node}/{machine.vmid}",
                        machine.address.split("/")[0],
                        host.recipe,
                        machine,
                    )
                require(target.address not in addresses, "duplicate address")
                addresses.add(target.address)
                validate_recipe(target)
                self._hosts[name] = provider, target
        require(self.providers, "at least one provider")

    def host(self, name):
        if name not in self._hosts:
            raise ConfigurationError("host must have exactly one allocation")
        return self._hosts[name]
