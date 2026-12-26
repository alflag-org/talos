"""Public API for site-owned infrastructure and host recipes."""

from .bootstrap import cloud_init_host_key, host_public_key
from .cli import exclusive, host_action, host_cli, image_cli, provider_api, running_uuid
from .cloud import VM, BootDisk, DataDisk, MountPoint, Template, image_name, public_key
from .config import Infrastructure, ManagedProvider, ProxmoxProvider
from .container_images import ContainerTemplate
from .containers import Container, RegisteredContainer
from .errors import AuthenticationError, ConfigurationError, OperationError
from .guests import occupied
from .images import ensure_image
from .services import HAProxyBinding, Route
from .targets import Host, Machine, Recipe, Target, VerifiedHost

__all__ = [
    "VM",
    "AuthenticationError",
    "BootDisk",
    "ConfigurationError",
    "Container",
    "ContainerTemplate",
    "DataDisk",
    "MountPoint",
    "cloud_init_host_key",
    "ensure_image",
    "host_action",
    "host_public_key",
    "occupied",
    "provider_api",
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
