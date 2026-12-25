"""Public API for site-owned infrastructure and host recipes."""

from .cli import exclusive, host_cli, image_cli, running_uuid
from .cloud import VM, BootDisk, Template, public_key
from .config import Infrastructure, ManagedProvider, ProxmoxProvider
from .containers import Container
from .errors import AuthenticationError, ConfigurationError, OperationError
from .services import HAProxyBinding, Route
from .targets import Host, Machine, Recipe, Target, VerifiedHost

__all__ = [
    "VM",
    "AuthenticationError",
    "BootDisk",
    "ConfigurationError",
    "Container",
    "HAProxyBinding",
    "Host",
    "Infrastructure",
    "Machine",
    "ManagedProvider",
    "OperationError",
    "ProxmoxProvider",
    "Recipe",
    "Route",
    "Target",
    "Template",
    "VerifiedHost",
    "exclusive",
    "host_cli",
    "image_cli",
    "public_key",
    "running_uuid",
]
