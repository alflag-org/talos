"""Resolve only the credentials needed for the selected operation."""

import argparse
import fcntl
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from atlas_core.secrets import (
    SecretConfigurationError,
    SecretResolutionError,
    load_provider,
)

from .config import load_config
from .errors import AuthenticationError, ConfigurationError, SynchronizationError
from .http import client
from .proxmox import Proxmox
from .recipes import RECIPES
from .registry import Registry
from .runner import Deferred, Run
from .sync import apply, display_plan, plan
from .targets import Target, resolve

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


def arguments(argv, command):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    parser.add_argument("--config", type=Path, default=Path("/etc/talos/config.yml"))
    if command == "registry-sync":
        parser.add_argument("--provider")
        parser.add_argument("--apply", action="store_true")
    else:
        modes = parser.add_subparsers(dest="mode", required=True)
        modes.add_parser("list")
        for mode in ("plan", "run"):
            operations = modes.add_parser(mode).add_subparsers(
                dest="recipe", required=True
            )
            for key, recipe in RECIPES.items():
                op = operations.add_parser(key, allow_abbrev=False)
                op.add_argument("--provider")
                if recipe.target != "cluster":
                    op.add_argument("name")
                if recipe.target == "service":
                    op.add_argument("--service", required=True)
                if recipe.target == "destructive":
                    op.add_argument(
                        "--confirm",
                        required=mode == "run",
                        metavar="CLUSTER/NODE/VMID/UUID",
                    )
    return parser.parse_args(argv)


def main(argv=None, *, command="registry-sync"):
    args = arguments(argv, command)
    registry = command == "registry-sync"
    if not registry and args.mode == "list":
        for name in sorted(RECIPES):
            print(name)
        return 0
    write = args.apply if registry else args.mode == "run"
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
        with exclusive(args.config, write and not registry), ExitStack() as stack:
            config = load_config(
                args.config, provider=args.provider, registry_required=registry
            )
            if registry:
                names = [
                    f"{config.provider}.api_token_{field}" for field in ("id", "secret")
                ] + list(SECRET_NAMES[2:])
                values = credentials(names)
                sync_registry(config, values, emit, write, names)
                return 0
            recipe = RECIPES[args.recipe]
            target, host, services = resolve(config, recipe, args)
            api = None
            if config.kind == "proxmox":
                role = recipe.token if write else "api"
                names = [
                    f"{config.provider}.{role}_token_{field}"
                    for field in ("id", "secret")
                ]
                values = credentials(names)
                session = stack.enter_context(
                    client(config.proxmox_url, authorization(values, names))
                )
                api = Proxmox(session, config.tls_server_name)
            run = Run(preview=not write, emit=emit)
            inputs = Target.bind(config, api, target, host, services, args)
            emit(
                f"{args.mode} {args.recipe} provider={config.provider} target={host.external_id if host else config.scope}"
            )
            recipe.execute(run, inputs)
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
