"""Resolve only the credentials needed for the selected operation."""

import argparse
import fcntl
import sys
from contextlib import ExitStack, contextmanager
from functools import cache, partial
from pathlib import Path

from atlas_core.secrets import (
    SecretConfigurationError,
    SecretResolutionError,
    load_provider,
)

from . import images
from .config import load_config
from .errors import AuthenticationError, ConfigurationError, OperationError
from .http import client
from .proxmox import Proxmox
from .recipes import ACTIONS, HostRecipe
from .runner import Run
from .targets import resolve

CONFIG_PATH = Path("/etc/talos/config.yml")


def credentials(names):
    retrieved = load_provider().get_many(names)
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
def exclusive(path, enabled):
    if not enabled:
        yield
        return
    with path.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationError("another recipe is active") from None
        yield


def token_names(provider, role):
    return [f"{provider}.{role}_token_{field}" for field in ("id", "secret")]


def arguments(command, argv):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    if command == "host-ctl":
        parser.add_argument("action", choices=ACTIONS)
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


def dispatch(command, args, settings, stack, values, emit):
    @cache
    def api(provider, role):
        source = settings.providers[provider]
        names = token_names(provider, role)
        values.update(credentials(names))
        session = stack.enter_context(
            client(source.proxmox_url, authorization(values, names))
        )
        return Proxmox(session, source.tls_server_name)

    if command == "host-ctl":
        config = settings.host_provider(args.host)
        host, services = resolve(config, args.action, args.host)
        emit(
            f"{args.action} {host.name} provider={config.alias} target={host.external_id}"
        )
        recipe = HostRecipe(
            Run(emit=emit), config, host, services, partial(api, config.alias)
        )
        recipe.execute(args.action)
    else:
        images.execute(settings, args.action, args.name, api, emit)


def main(command, argv=None):
    args = arguments(command, argv)
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
        with exclusive(CONFIG_PATH, args.action != "status"), ExitStack() as stack:
            dispatch(command, args, load_config(CONFIG_PATH), stack, values, emit)
        return 0
    except (SecretConfigurationError, SecretResolutionError):
        emit("Error: required Atlas secrets are unavailable", file=sys.stderr)
        return 2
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
