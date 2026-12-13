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
class Provider:
    alias: str
    kind: str
    atlas: str
    proxmox_url: str | None
    scope: str
    tls_server_name: str | None
    cloud: dict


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


@dataclass(frozen=True)
class Settings:
    providers: dict[str, Provider]
    registry_url: str | None
    locations: dict[str, str]

    def host_provider(self, name):
        matches = [
            p
            for p in self.providers.values()
            if name in (p.cloud.get("vms", {}) if p.kind == "proxmox" else p.cloud)
        ]
        if len(matches) != 1:
            raise ConfigurationError("host must have exactly one allocation")
        return matches[0]

    def select(self, name):
        if name is None:
            return list(self.providers.values())
        matches = [p for p in self.providers.values() if name in (p.alias, p.scope)]
        if len(matches) != 1:
            raise ConfigurationError("unknown or ambiguous provider")
        return matches


def _provider(provider, source, atlas):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", provider):
        raise ConfigurationError("invalid provider name")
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
    elif kind == "managed" and set(source) == {"type", "machines"}:
        url = server_name = None
        scope = provider
        cloud = source["machines"]
    else:
        raise ConfigurationError("unsupported provider for this operation")
    if not isinstance(cloud, dict) or (
        kind == "proxmox" and not isinstance(cloud.get("vms", {}), dict)
    ):
        raise ConfigurationError("invalid provider settings")
    return Provider(provider, kind, atlas, url, scope, server_name, cloud)


def load_config(path: Path) -> Settings:
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=ConfigLoader)
        if not isinstance(raw, dict) or set(raw) - {"providers", "registry", "atlas"}:
            raise ConfigurationError("invalid configuration keys")
        atlas = _text(raw.get("atlas", "/home/ops/.local/bin/atlas"))
        if not Path(atlas).is_absolute():
            raise ConfigurationError("Atlas executable must be absolute")
        entries = raw["providers"]
        if not isinstance(entries, dict) or not entries:
            raise ConfigurationError("at least one provider is required")
        providers = {
            name: _provider(name, source, atlas) for name, source in entries.items()
        }
        if len({p.scope for p in providers.values()}) != len(providers):
            raise ConfigurationError("duplicate provider scope")
        registry = raw.get("registry", {})
        if not isinstance(registry, dict) or set(registry) - {"url", "locations"}:
            raise ConfigurationError("invalid registry configuration keys")
        locations = registry.get("locations", {})
        if not isinstance(locations, dict) or any(
            name not in providers
            or providers[name].kind != "proxmox"
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
            for name, slug in locations.items()
        ):
            raise ConfigurationError(
                "registry.locations requires provider names and existing Location slugs"
            )
        return Settings(
            providers, _url(registry["url"]) if "url" in registry else None, locations
        )
    except ConfigurationError:
        raise
    except Exception:
        raise ConfigurationError("configuration could not be read") from None
