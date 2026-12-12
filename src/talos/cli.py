"""Resolve only the credentials needed for the selected operation."""

import argparse
import fcntl
import json
import sys
from contextlib import contextmanager
from pathlib import Path

from atlas_core.secrets import (
    SecretConfigurationError,
    SecretResolutionError,
    load_provider,
)

from .cloud import allocation
from .config import load_config
from .errors import AuthenticationError, ConfigurationError, SynchronizationError
from .guests import provision, status
from .http import client
from .proxmox import Proxmox
from .registry import Registry
from .sync import apply, display_plan, plan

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
            not isinstance(value, str)
            or not value
            or "\r" in value
            or "\n" in value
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
            raise SynchronizationError("another Proxmox operation is active") from None
        yield


def sync_registry(config, values, emit, write):
    registry_headers = {
        "CF-Access-Client-Id": values[SECRET_NAMES[2]],
        "CF-Access-Client-Secret": values[SECRET_NAMES[3]],
    }
    with (
        client(config.proxmox_url, authorization(values, SECRET_NAMES)) as pve_http,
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


def main(argv=None, *, command="registry-sync"):
    registry = command == "registry-sync"
    create = command in ("vm", "template")
    parser = argparse.ArgumentParser(
        prog=command if registry else f"pve-{command}", allow_abbrev=False,
    )
    parser.add_argument("--config", type=Path, default=Path("/etc/talos/config.yml"))
    if create:
        parser.add_argument("name", help="Declared allocation name")
    if registry or create:
        parser.add_argument("--apply", action="store_true", help="Apply the displayed operation")
    args = parser.parse_args(argv)
    values = {}

    def emit(message, file=None):
        for value in sorted(values.values(), key=len, reverse=True):
            if value:
                message = message.replace(value, "[REDACTED]")
        print(message, file=file)

    try:
        with exclusive(args.config, create and args.apply):
            config = load_config(args.config, registry_required=registry)
            if registry:
                values = credentials(SECRET_NAMES)
                sync_registry(config, values, emit, args.apply)
                return 0
            target = allocation(config.cloud, command, args.name) if create else None
            role = command if create and args.apply else "api"
            names = [f"proxmox.{role}_token_{field}" for field in ("id", "secret")]
            values = credentials(names)
            with client(config.proxmox_url, authorization(values, names)) as session:
                api = Proxmox(session, config.tls_server_name)
                if create:
                    provision(api, config.scope, target, args.apply, emit)
                else:
                    emit(json.dumps(status(api, config.scope), sort_keys=True))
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
