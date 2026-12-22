"""Resolve one API token per Proxmox provider."""

import argparse
import fcntl
import sys
from contextlib import ExitStack, contextmanager
from functools import cache

from . import containers, images
from .errors import AuthenticationError, ConfigurationError, OperationError
from .guests import Guest, machine_id
from .http import client
from .proxmox import Proxmox
from .recipes import ACTIONS, HostRecipe
from .runner import Run
from .targets import resolve


def credentials(settings, names):
    try:
        retrieved = settings.secrets(names)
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


def arguments(command, argv):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    if command == "host-ctl":
        parser.add_argument("action", choices=(*ACTIONS, "stage"))
        parser.add_argument("host", metavar="HOST")
    elif command == "image-ctl":
        parser.set_defaults(name=None)
        actions = parser.add_subparsers(dest="action", required=True)
        actions.add_parser("status", help="list image placements and consumers")
        for verb in ("create", "delete"):
            actions.add_parser(verb).add_argument("name", metavar="IMAGE")
    else:
        parser.error("unknown command")
    return parser.parse_args(argv)


def connect(stack, settings, source, values):
    names = token_names(source.alias)
    values.update(credentials(settings, names))
    session = stack.enter_context(
        client(source.url.rstrip("/"), authorization(values, names))
    )
    return Proxmox(session, source.tls_server_name)


def running_uuid(settings, name):
    """Read the independently verified UUID for manual convergence under the site lock."""
    provider, host = settings.host(name)
    if not host.vm:
        raise ConfigurationError("expected a virtual machine")
    with ExitStack() as stack:
        api = connect(stack, settings, provider, {})
        config, state = Guest(api, provider.scope, host.vm).observe()
        if state != "running":
            raise OperationError("guest is not running")
        return machine_id(config)


def dispatch(command, args, settings, stack, values, emit):
    @cache
    def api(provider):
        return connect(stack, settings, settings.providers[provider], values)

    if command == "host-ctl":
        if args.action == "stage":
            if args.host not in settings.containers:
                raise ConfigurationError("expected a staging container")
            config, ct = settings.containers[args.host]
            containers.stage(Run(emit=emit), api(config.alias), config.scope, ct)
            return
        config, host = settings.host(args.host)
        services = resolve(settings.atlas, host, args.action)
        emit(
            f"{args.action} {host.name} provider={config.alias} target={host.external_id}"
        )
        recipe = HostRecipe(
            Run(emit=emit),
            config,
            host,
            services,
            api(config.alias) if host.vm else None,
            settings.atlas,
        )
        recipe.execute(args.action)
    else:
        images.execute(settings, args.action, args.name, api, emit)


def main(command, build, *, lock, argv=None):
    args = arguments(command, argv)
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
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


def image_cli(build, *, lock, argv=None):
    return main("image-ctl", build, lock=lock, argv=argv)
