"""Resolve one API token per Proxmox provider."""

import argparse
import fcntl
import json
import sys
from contextlib import ExitStack, contextmanager
from functools import cache

from . import containers, images
from .config import _validate_provider, container_target
from .errors import AuthenticationError, ConfigurationError, OperationError
from .guests import machine_id
from .http import client
from .lifecycle import ACTIONS, HostLifecycle
from .proxmox import Proxmox
from .runner import Run
from .targets import resolve


def credentials(secrets, names):
    try:
        retrieved = secrets(names)
    except Exception:
        raise AuthenticationError(
            "required credentials could not be resolved"
        ) from None
    if (
        not isinstance(retrieved, dict)
        or set(retrieved) != set(names)
        or any(
            not isinstance(value, str) or not value or "\r" in value or "\n" in value
            for value in retrieved.values()
        )
    ):
        raise AuthenticationError("required credentials could not be resolved")
    return retrieved


def authorization(values, names):
    return {"Authorization": f"PVEAPIToken={values[names[0]]}={values[names[1]]}"}


@contextmanager
def exclusive(path, enabled=True):
    if not enabled:
        yield
        return
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationError("another recipe is active") from None
        yield


def token_names(provider):
    return [f"{provider}.api_token_{field}" for field in ("id", "secret")]


def arguments(command, argv, resolver=None):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    if command == "host-ctl":
        parser.add_argument("action", choices=(*ACTIONS, "stage", "status"))
        parser.add_argument("host", metavar="HOST")
    elif command == "image-ctl":
        parser.set_defaults(name=None)
        actions = parser.add_subparsers(dest="action", required=True)
        if resolver:
            actions.add_parser(
                "resolve", help="print generation inputs without publishing"
            ).add_argument("name", metavar="FAMILY")
        actions.add_parser("status", help="list image placements and consumers")
        for verb in ("create", "delete"):
            actions.add_parser(verb).add_argument("name", metavar="IMAGE")
    else:
        parser.error("unknown command")
    return parser.parse_args(argv)


@contextmanager
def provider_api(provider, secrets, *, _values=None):
    """Use an authenticated provider connection under the site's operation lock."""
    _validate_provider(provider)
    names = token_names(provider.alias)
    values = credentials(secrets, names)
    if _values is not None:
        _values.update(values)
    with client(provider.url.rstrip("/"), authorization(values, names)) as session:
        yield Proxmox(session, provider.tls_server_name)


def connect(stack, settings, source, values):
    return stack.enter_context(provider_api(source, settings.secrets, _values=values))


def running_uuid(settings, name):
    """Read the independently verified UUID for manual convergence under the site lock."""
    provider, host = settings.host(name)
    if not host.vm:
        raise ConfigurationError("expected a virtual machine")
    with ExitStack() as stack:
        machine = provider.bind(
            host, lambda alias: connect(stack, settings, settings.providers[alias], {})
        )
        config, state = machine.observe()
        if state != "running":
            raise OperationError("guest is not running")
        return machine_id(config)


def dispatch(command, args, settings, stack, values, emit):
    @cache
    def api(provider):
        return connect(stack, settings, settings.providers[provider], values)

    if command == "image-ctl":
        return images.execute(settings, args.action, args.name, api, emit)
    name, action = args.host, args.action
    run = Run(emit=emit)
    if name in settings.containers:
        config, ct = settings.containers[name]
        if action == "status":
            return containers.operate(run, api(config.alias), config, ct, action)
        lifecycle = None
        if name in config.container_recipes:
            target = container_target(config, ct)
            # Power and removal use the provider's container allocation callback.
            routes = resolve(
                settings.atlas,
                target,
                "verify" if action in {"start", "stop", "delete"} else action,
            )
            machine = containers.ContainerGuest(api(config.alias), config, ct)
            lifecycle = HostLifecycle(run, target, routes, machine, settings.atlas)
            if action in {"create", "verify", "in", "out"}:
                return lifecycle.execute(action)
        if action in ("start", "stop") and ct.mac:
            return containers.operate(
                run, api(config.alias), config, ct, action, lifecycle=lifecycle
            )
        if isinstance(ct, containers.RegisteredContainer):
            raise ConfigurationError("expected a registered container power action")
        if action == "delete" and ct.mac:
            return containers.delete(
                run, api(config.alias), config, ct, lifecycle=lifecycle
            )
        if action not in ("stage", "create") or (action == "create") != bool(ct.mac):
            raise ConfigurationError("incorrect action for container allocation")
        if ct.image:
            return containers.create(run, api(config.alias), config, ct)
        return containers.stage(run, api(config.alias), config.scope, ct)
    if action == "stage":
        raise ConfigurationError("expected a container")
    config, host = settings.host(name)
    if action == "status":
        if not host.vm:
            raise ConfigurationError("expected a Proxmox guest")
        result = config.bind(host, api).status()
        emit(json.dumps(result, sort_keys=True))
        return result
    routes = resolve(settings.atlas, host, action)
    emit(f"{action} {host.name} provider={config.alias} target={host.external_id}")
    machine = config.bind(host, api)
    return HostLifecycle(run, host, routes, machine, settings.atlas).execute(action)


def host_action(settings, action, name, *, emit=print):
    """Run a pre-resolved host operation. The caller owns the operation lock."""
    if action not in (*ACTIONS, "status", "stage"):
        raise ConfigurationError("unsupported host action")
    values = {}

    def safe_emit(message):
        for value in sorted(values.values(), key=len, reverse=True):
            message = message.replace(value, "[REDACTED]")
        emit(message)

    with ExitStack() as stack:
        args = argparse.Namespace(action=action, host=name)
        return dispatch("host-ctl", args, settings, stack, values, safe_emit)


def main(command, build, *, lock, argv=None, resolver=None):
    args = arguments(command, argv, resolver)
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
        if args.action == "resolve":
            emit(json.dumps(resolver(args.name), sort_keys=True))
            return 0
        with exclusive(lock, args.action != "status"), ExitStack() as stack:
            settings = (
                build(args.action, args.host) if command == "host-ctl" else build()
            )
            dispatch(command, args, settings, stack, values, emit)
        return 0
    except OSError:
        emit("Error: configuration or lock unavailable", file=sys.stderr)
        return 2
    except (ConfigurationError, AuthenticationError) as error:
        emit(f"Error: {error}", file=sys.stderr)
        return 2
    except OperationError as error:
        emit(f"Error: {error}", file=sys.stderr)
        return 1
    except Exception:
        emit("Error: operation failed", file=sys.stderr)
        return 1


def host_cli(build, *, lock, argv=None):
    return main("host-ctl", build, lock=lock, argv=argv)


def image_cli(build, *, lock, argv=None, resolver=None):
    return main("image-ctl", build, lock=lock, argv=argv, resolver=resolver)
