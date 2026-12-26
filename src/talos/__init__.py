"""Public API for site-owned infrastructure and host recipes."""

from .bootstrap import host_public_key
from .cli import exclusive, host_cli, image_cli, running_uuid
from .cloud import VM, BootDisk, Template, image_name, public_key
from .config import Infrastructure, ManagedProvider, ProxmoxProvider
from .container_images import ContainerTemplate
from .containers import Container, RegisteredContainer
from .errors import AuthenticationError, ConfigurationError, OperationError
from .services import HAProxyBinding, Route
from .targets import Host, Machine, Recipe, Target, VerifiedHost

__all__ = [
    "VM",
    "AuthenticationError",
    "BootDisk",
    "ConfigurationError",
    "Container",
    "ContainerTemplate",
    "host_public_key",
    "image_name",
    "HAProxyBinding",
    "Host",
    "Infrastructure",
    "Machine",
    "ManagedProvider",
    "OperationError",
    "ProxmoxProvider",
    "RegisteredContainer",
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
