"""Load non-secret endpoint and synchronization settings."""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .errors import ConfigurationError


class ConfigLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys rather than silently replacing settings."""


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ConfigurationError("duplicate configuration key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


ConfigLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


@dataclass(frozen=True)
class Config:
    provider: str
    kind: str
    atlas: str
    proxmox_url: str | None
    scope: str
    tls_server_name: str | None
    cloud: dict
    registry_url: str | None
    location: str | None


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


def host_provider(providers, host):
    """A name must identify exactly one declared VM or preinstalled machine."""
    matches = []
    for alias, source in providers.items():
        if source["type"] == "proxmox":
            machines = source.get("cloud", {}).get("vms", {})
        elif source["type"] == "managed":
            machines = source["machines"]
        else:
            raise ConfigurationError("unknown provider type")
        if not isinstance(machines, dict):
            raise ConfigurationError("invalid machine declarations")
        if host in machines:
            matches.append(alias)
    if len(matches) != 1:
        raise ConfigurationError("host must have exactly one allocation")
    return matches[0]


def load_config(
    path: Path, *, host=None, provider=None, registry_required=True
) -> Config:
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=ConfigLoader)
        if not isinstance(raw, dict) or set(raw) - {"providers", "registry", "atlas"}:
            raise ConfigurationError("invalid configuration keys")
        providers = raw["providers"]
        if not isinstance(providers, dict) or not providers:
            raise ConfigurationError("at least one provider is required")
        if host is not None:
            provider = host_provider(providers, host)
        elif provider is None and len(providers) == 1:
            provider = next(iter(providers))
        if provider not in providers or not re.fullmatch(
            r"[a-z][a-z0-9-]{0,62}", provider
        ):
            raise ConfigurationError("select a configured --provider")
        source = providers[provider]
        kind = source["type"]
        if kind == "proxmox":
            if set(source) - {"type", "url", "cluster", "tls_server_name", "cloud"}:
                raise ConfigurationError("invalid proxmox configuration keys")
            url = _url(source["url"])
            scope = _text(source["cluster"])
            server_name = source.get("tls_server_name")
            if server_name is not None and not re.fullmatch(
                r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", server_name
            ):
                raise ConfigurationError("invalid TLS server name")
            cloud = source.get("cloud", {})
        elif (
            kind == "managed"
            and set(source) == {"type", "machines"}
            and not registry_required
        ):
            url = server_name = None
            scope = provider
            cloud = source["machines"]
        else:
            raise ConfigurationError("unsupported provider for this operation")
        atlas = _text(raw.get("atlas", "/home/ops/.local/bin/atlas"))
        if not Path(atlas).is_absolute() or not isinstance(cloud, dict):
            raise ConfigurationError("invalid Atlas executable or provider settings")
        registry = raw.get("registry", {})
        if registry_required and not {"url", "location"} <= set(registry):
            raise ConfigurationError(
                "registry.location must select a verified existing Location"
            )
        if set(registry) - {"url", "location"}:
            raise ConfigurationError("invalid registry configuration keys")
        location = _text(registry["location"]) if "location" in registry else None
        if location and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", location):
            raise ConfigurationError("registry.location must be a Location slug")
        return Config(
            provider,
            kind,
            atlas,
            url,
            scope,
            server_name,
            cloud,
            _url(registry["url"]) if "url" in registry else None,
            location,
        )
    except ConfigurationError:
        raise
    except Exception:
        raise ConfigurationError("configuration could not be read") from None
