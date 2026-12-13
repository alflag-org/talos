"""Proxmox API access and validation of live VM settings."""

import re
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from .errors import AuthenticationError, OperationError
from .http import request


def node_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
        raise OperationError("invalid Proxmox node name")
    return value.strip()


def positive(value):
    if type(value) is not int or not 0 < value <= 2**53 - 1:
        raise OperationError("source has an invalid resource quantity")
    return value


def properties(value):
    if not isinstance(value, str):
        raise OperationError("source has invalid guest configuration")
    result = {}
    for entry in value.split(","):
        key, sep, val = entry.partition("=")
        key, val = (key, val) if sep else ("volume", key)
        if not key or not val or key in result:
            raise OperationError("source has invalid guest configuration")
        result[key] = val
    return result


def boot_disk_mib(config):
    """Talos VMs boot from scsi0. The Cloud-Init drive is never data capacity."""
    disk = properties(config.get("scsi0"))
    volume = disk.get("file", disk.get("volume", ""))
    if (
        not volume
        or disk.get("media", "disk") != "disk"
        or re.search(r"(?:^|[/:-])(?:vm-\d+-)?cloudinit(?:$|\.)", volume)
    ):
        raise OperationError("invalid boot disk")
    value = disk.get("size")
    if not isinstance(value, str):
        raise OperationError("data disk capacity is unavailable")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPE]?)", value)
    if not match:
        raise OperationError("data disk capacity is invalid")
    try:
        amount = Decimal(match[1]) * 1024 ** (
            " KMGTPE".index(match[2]) if match[2] else 0
        )
        if amount <= 0:
            raise ValueError
        return positive(
            int((amount / 1024**2).to_integral_value(rounding=ROUND_CEILING))
        )
    except (InvalidOperation, ValueError):
        raise OperationError("data disk capacity is invalid") from None


def cpu_count(config):
    capacity = positive(config.get("cores", 1)) * positive(config.get("sockets", 1))
    return positive(config.get("vcpus", capacity))


def memory_mib(config):
    memory = config.get("memory", 512)
    if isinstance(memory, str):
        opts = properties(memory)
        memory = opts.get("current", opts.get("volume"))
        if not memory or not memory.isdecimal():
            raise OperationError("invalid VM memory configuration")
        memory = int(memory)
    return positive(memory)


class Proxmox:
    def __init__(self, client, tls_server_name=None):
        self.client = client
        self.extensions = {"sni_hostname": tls_server_name} if tls_server_name else {}

    def call(self, method, path, **kwargs):
        response = request(
            self.client,
            method,
            "/api2/json" + path,
            extensions=self.extensions,
            **kwargs,
        )
        if not isinstance(response, dict) or "data" not in response:
            raise OperationError("API returned invalid Proxmox data")
        return response["data"]

    def get(self, endpoint, **params):
        return self.call("GET", endpoint, params=params)

    def resources(self):
        # Cluster listings silently omit guests outside the token's audit scope.
        permissions = self.get("/access/permissions", path="/")
        if not isinstance(permissions, dict) or not all(
            permissions.get("/", {}).get(name) == 1
            for name in ("Sys.Audit", "VM.Audit")
        ):
            raise AuthenticationError(
                "Proxmox token requires cluster-wide Sys.Audit and VM.Audit"
            )
        resources = self.get("/cluster/resources")
        if not isinstance(resources, list):
            raise OperationError("API returned invalid Proxmox resources")
        for resource in resources:
            if not isinstance(resource, dict) or not isinstance(
                resource.get("type"), str
            ):
                raise OperationError("API returned invalid Proxmox resource")
        return resources
