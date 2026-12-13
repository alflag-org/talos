"""Resolve only the credentials needed for the selected operation."""

import argparse
import fcntl
import json
import sys
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path

from atlas_core.secrets import (
    SecretConfigurationError,
    SecretResolutionError,
    load_provider,
)

from . import guests
from .cloud import allocation
from .config import load_config
from .errors import AuthenticationError, ConfigurationError, SynchronizationError
from .http import client
from .proxmox import Proxmox
from .recipes import ACTIONS, HostRecipe
from .registry import Registry
from .runner import Deferred, Run
from .sync import apply, display_plan, plan
from .targets import resolve

CONFIG_PATH = Path("/etc/talos/config.yml")

SECRET_NAMES = (
    "proxmox.api_token_id",
    "proxmox.api_token_secret",
    "global_registry.access_client_id",
    "global_registry.access_client_secret",
)


def credentials(names):
    retrieved = load_provider().get_many(list(names))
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
            raise SynchronizationError("another recipe is active") from None
        yield


def sync_registry(config, values, emit, write, names):
    registry_headers = {
        "CF-Access-Client-Id": values[SECRET_NAMES[2]],
        "CF-Access-Client-Secret": values[SECRET_NAMES[3]],
    }
    with (
        client(config.proxmox_url, authorization(values, names)) as pve_http,
        client(config.registry_url, registry_headers) as registry_http,
    ):
        registry = Registry(registry_http)
        location_id = registry.location_id(config.location)
        nodes, guests = Proxmox(pve_http, config.tls_server_name).assets()
        filters = {"source": "proxmox", "source_scope": config.scope}
        changes = plan(
            nodes,
            guests,
            registry.list("devices", **filters),
            registry.list("virtual-machines", **filters),
            config.scope,
            location_id,
        )
        display_plan(changes, emit)
        if write:
            apply(changes, registry, emit)


def arguments(command, argv):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    if command == "host-ctl":
        parser.add_argument("action", choices=ACTIONS)
        parser.add_argument("host", metavar="HOST")
        parser.set_defaults(config=CONFIG_PATH, provider=None, apply=True)
    else:
        parser.set_defaults(host=None, apply=False)
        parser.add_argument("--config", type=Path, default=CONFIG_PATH)
        parser.add_argument("--provider")
        if command == "image-prepare":
            parser.add_argument("name", metavar="TEMPLATE")
        if command != "provider-status":
            parser.add_argument(
                "--apply", action="store_true", help="apply changes (default: preview)"
            )
    return parser.parse_args(argv)


def main(command, argv=None):
    args = arguments(command, argv)
    registry = command == "registry-sync"
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
        with exclusive(args.config, args.apply and not registry), ExitStack() as stack:
            config = load_config(
                args.config,
                host=args.host,
                provider=args.provider,
                registry_required=registry,
            )
            if registry:
                names = [
                    f"{config.provider}.api_token_{field}" for field in ("id", "secret")
                ] + list(SECRET_NAMES[2:])
                values = credentials(names)
                sync_registry(config, values, emit, args.apply, names)
                return 0

            @cache
            def api(role):
                names = [
                    f"{config.provider}.{role}_token_{field}"
                    for field in ("id", "secret")
                ]
                values.update(credentials(names))
                session = stack.enter_context(
                    client(config.proxmox_url, authorization(values, names))
                )
                return Proxmox(session, config.tls_server_name)

            run = Run(preview=not args.apply, emit=emit)
            if command == "host-ctl":
                host, services = resolve(config, args.action, args.host)
                emit(
                    f"{args.action} {host.name} provider={config.provider} target={host.external_id}"
                )
                recipe = HostRecipe(run, config, host, services, api)
                recipe.execute(args.action)
            elif config.kind != "proxmox":
                raise ConfigurationError("operation requires a Proxmox provider")
            elif command == "provider-status":
                with run.step("provider.status"):
                    emit(
                        json.dumps(
                            guests.status(api("api"), config.scope), sort_keys=True
                        )
                    )
            elif command == "image-prepare":
                image = allocation(config.cloud, "template", args.name)
                guests.prepare_image(
                    run, api("template" if args.apply else "api"), config.scope, image
                )
            else:
                raise ConfigurationError("unknown command")
        return 0
    except Deferred:
        emit("Remaining steps not evaluated")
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
    except SynchronizationError as error:
        emit(f"Error: {error}", file=sys.stderr)
        return 1
    except Exception:
        emit("Error: operation failed", file=sys.stderr)
        return 1
