"""Reviewed Python recipes. Only the selected operation can request write access."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import guests
from .errors import ConfigurationError, SynchronizationError
from .runner import Run
from .services import invoke, probe_dns
from .targets import Target

API_VERSION = 1


@dataclass(frozen=True)
class Recipe:
    execute: Callable[[Run, Target], None]
    target: str = "host"
    token: str = "api"
    managed: bool = False
    requires_services: bool = False


def cluster(r, p):
    with r.step("provider.status"):
        r.emit(json.dumps(guests.status(p.api, p.scope), sort_keys=True))


def create(r, p):
    guests.provision(r, p.api, p.scope, p.allocation)


def running(p):
    if p.guest is None:
        return p.host.external_id.rsplit("/", 1)[1]
    config, state = p.guest.observe()
    if state != "running":
        raise SynchronizationError("guest is stopped, run hosts/start explicitly")
    return p.guest.incarnation(config).rsplit("/", 1)[1]


def configure(r, p):
    with r.step("placement.identity"):
        uid = running(p)
    components = ["foundation", *p.host.operations.get("components", [])]
    r.emit("PROVISION " + ", ".join(components))
    for component in components:
        with r.step(f"provision.{component}"):
            r.write(
                f"delegate {component} to Provisioning",
                invoke,
                p.atlas,
                "provision",
                "--component",
                component,
                "--limit",
                p.host.name,
                "--address",
                p.host.address,
                "--machine-id",
                uid,
                timeout=3600,
            )
        if component.startswith("dns-"):
            with r.step("application.answer"):
                probe_dns(
                    p.host.address,
                    p.host.operations["dns_zone"],
                    recursive=component == "dns-recursive",
                )


def build(r, p):
    if p.guest is not None:
        create(r, p)
    configure(r, p)


def start(r, p):
    with r.step("infra.start"):
        p.guest.power(r, True)


def inactive(services):
    for service in services.values():
        status = service.state()
        if status.active or not status.drained:
            raise SynchronizationError("a service is active or still draining")


def stop(r, p):
    with r.step("traffic.detached"):
        inactive(p.services)
    with r.step("infra.shutdown"):
        p.guest.power(r, False)


def service_in(r, p):
    service = p.services[p.service]
    with r.step("readiness.target"):
        running(p)
    with r.step("readiness.service"):
        state = service.state()
        service.ready(state)
    with r.step("traffic.admit"):
        if not state.active:
            r.write("admit member", service.set_active, True)
    with r.step("traffic.verify"):
        r.wait(lambda: serving(service), 60)


def serving(service):
    state = service.state()
    return state.active and state.healthy


def withdraw(r, p, name):
    service = p.services[name]
    with r.step(f"traffic.{name}.withdraw"):
        if service.state().active:
            r.write("withdraw member", service.set_active, False)
    with r.step(f"traffic.{name}.drain"):
        r.wait(lambda: drained(service), 300)


def drained(service):
    state = service.state()
    if state.active:
        raise SynchronizationError("member still active after withdrawal")
    return state.drained


def service_out(r, p):
    with r.step("placement.identity"):
        if p.guest is not None:
            p.guest.observe()
    withdraw(r, p, p.service)


def retire_command(p, action):
    invoke(
        p.atlas,
        p.host.operations["retirement"],
        action,
        p.confirm,
        p.host.address,
        timeout=3600,
    )


def removal(r, p, *, retire):
    with r.step("retirement.identity"):
        observed = p.guest.observe(missing_ok=True)
        if observed is not None:
            expected = p.guest.deletion_id(observed, stopped=not retire)
            r.emit(f"TARGET {expected}")
            if p.confirm and p.confirm != expected:
                raise SynchronizationError(
                    "confirmation does not match guest incarnation"
                )
        elif not retire:
            r.emit("ABSENT no guest to delete")
            return
        elif not p.confirm:
            raise ConfigurationError(
                "use the original --confirm for cleanup after deletion"
            )
        if r.preview and not p.confirm:
            p = replace(p, confirm=expected)
    if observed is not None:
        if retire:
            with r.step("retirement.preflight"):
                retire_command(p, "authorize")
                for service in p.services.values():
                    service.state()
            for name in p.services:
                withdraw(r, p, name)
            with r.step("retirement.revalidate"):
                if p.guest.deletion_id(p.guest.observe(), stopped=False) != p.confirm:
                    raise SynchronizationError("guest replaced during withdrawal")
            stop(r, p)
        with r.step("retirement.stopped"):
            inactive(p.services)
            if p.guest.deletion_id(p.guest.observe()) != p.confirm:
                raise SynchronizationError("guest identity changed")
        if retire:
            with r.step("backup.preserve"):
                r.write("preserve a verified backup", retire_command, p, "preserve")
        with r.step("backup.verify"):
            retire_command(p, "verify-backup")
        with r.step("infra.delete"):
            inactive(p.services)
            p.guest.delete(r, p.confirm)
    if retire:
        with r.step("retirement.binding"):
            retire_command(p, "verify-retirement")
        for action in ("unregister", "release"):
            with r.step(f"retirement.{action}"):
                if p.guest.observe(missing_ok=True) is not None:
                    raise SynchronizationError("guest identity reused before cleanup")
                r.write(action, retire_command, p, action)


def retire(r, p):
    removal(r, p, retire=True)


def delete(r, p):
    removal(r, p, retire=False)


RECIPES = {
    "providers/status": Recipe(cluster, "cluster"),
    "images/prepare": Recipe(create, "template", "template"),
    "hosts/create": Recipe(create, token="vm"),
    "hosts/build": Recipe(build, token="vm", managed=True),
    "hosts/configure": Recipe(configure, managed=True),
    "hosts/start": Recipe(start, token="power"),
    "hosts/stop": Recipe(stop, token="power", requires_services=True),
    "hosts/delete": Recipe(delete, "destructive", "delete", requires_services=True),
    "hosts/retire": Recipe(retire, "destructive", "delete", requires_services=True),
    "service-in": Recipe(service_in, "service", managed=True),
    "service-out": Recipe(service_out, "service", managed=True),
}
