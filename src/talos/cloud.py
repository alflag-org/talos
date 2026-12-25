"""Validate the complete allocation set before resolving any credentials."""

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from ipaddress import IPv4Address, IPv4Interface

from .errors import ConfigurationError


def image_name(release, platform, generation):
    number(release, 40, 999, "release")
    require(platform in ("vm", "lxc"), "image platform")
    label(generation, "UTC image generation", r"[0-9]{14}")
    try:
        datetime.strptime(generation, "%Y%m%d%H%M%S")
    except ValueError:
        raise ConfigurationError("invalid UTC image generation") from None
    return f"fedora-{release}-{platform}-amd64-{generation}"


@dataclass(frozen=True)
class Template:
    name: str
    vmid: int
    node: str
    storage: str
    import_storage: str
    release: int
    build: str
    sha256: str

    @property
    def url(self):
        return (
            "https://download.fedoraproject.org/pub/fedora/linux/releases/"
            f"{self.release}/Cloud/x86_64/images/"
            f"Fedora-Cloud-Base-Generic-{self.release}-{self.build}.x86_64.qcow2"
        )


@dataclass(frozen=True, kw_only=True)
class BootDisk:
    """Options owned by the site for a VM's scsi0."""

    discard: bool = False
    ssd: bool = False
    iothread: bool = False

    def __post_init__(self):
        require(
            all(
                type(value) is bool for value in (self.discard, self.ssd, self.iothread)
            ),
            "boot disk options",
        )


@dataclass(frozen=True)
class VM:
    name: str
    vmid: int
    template: Template
    cores: int
    memory_mib: int
    disk_gib: int
    bridge: str
    address: str
    gateway: str
    dns: tuple[str, ...]
    ssh_key: str
    external_scsi1: str | None = None
    vlan_id: int | None = None
    cpu_model: str | None = None
    boot_disk: BootDisk | None = None


def identity(target):
    allocation = asdict(target)
    # An externally attached volume can be declared after the original clone.
    allocation.pop("external_scsi1", None)
    # Tuning the same disk must not reassign the VM or change its ownership marker.
    allocation.pop("boot_disk", None)
    # Optional settings must not change existing ownership markers.
    for key in ("vlan_id", "cpu_model", "mac", "image"):
        if allocation.get(key) is None:
            allocation.pop(key, None)
    payload = json.dumps(allocation, sort_keys=True).encode()
    return "talos-" + hashlib.sha256(payload).hexdigest()


def require(condition, field):
    if not condition:
        raise ConfigurationError(f"invalid cloud allocation ({field})")


def number(value, minimum, maximum, field):
    require(type(value) is int and minimum <= value <= maximum, field)
    return value


def label(value, field, pattern=r"[a-zA-Z][a-zA-Z0-9_-]{0,62}"):
    require(isinstance(value, str) and re.fullmatch(pattern, value), field)
    return value


def public_key(value):
    require(isinstance(value, str) and len(value.splitlines()) == 1, "ssh_key")
    kind, encoded, *_ = value.split()
    blob = base64.b64decode(encoded, validate=True)
    prefix = len(kind).to_bytes(4) + kind.encode()
    require(blob.startswith(prefix), "ssh_key")
    data = blob[len(prefix) :]
    if kind == "ssh-ed25519":
        require(len(data) == 36 and data[:4] == (32).to_bytes(4), "ssh_key")
    elif kind == "ssh-rsa":
        size = int.from_bytes(data[:4])
        modulus = data[4 + size :]
        require(
            0 < size <= 8
            and int.from_bytes(modulus[:4]) == len(modulus) - 4
            and int.from_bytes(modulus[4:]).bit_length() >= 3072,
            "ssh_key",
        )
    else:
        raise ConfigurationError("use an Ed25519 or RSA public key")
    return f"{kind} {encoded}"


def validate_template(image):
    require(isinstance(image, Template), "template")
    label(image.node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
    label(image.storage, "storage")
    label(image.import_storage, "import_storage")
    number(image.release, 40, 999, "release")
    label(image.build, "build", r"\d{1,3}\.\d{1,3}")
    label(image.sha256, "sha256", r"[a-f0-9]{64}")


def validate_vm(vm, templates):
    require(isinstance(vm, VM) and vm.template in templates, "template")
    require(vm.boot_disk is None or isinstance(vm.boot_disk, BootDisk), "boot disk")
    number(vm.cores, 1, 128, "cores")
    number(vm.memory_mib, 1024, 1048576, "memory_mib")
    number(vm.disk_gib, 5, 65536, "disk_gib")
    validate_network(vm)
    if vm.cpu_model is not None:
        label(vm.cpu_model, "cpu_model")
    if vm.external_scsi1 is not None:
        label(
            vm.external_scsi1,
            "external_scsi1",
            r"[A-Za-z][A-Za-z0-9_-]*:[A-Za-z0-9_./-]+",
        )


def validate_network(vm):
    label(vm.bridge, "bridge", r"[A-Za-z][A-Za-z0-9_-]{0,14}")
    if vm.vlan_id is not None:
        number(vm.vlan_id, 1, 4094, "vlan_id")
    address = IPv4Interface(vm.address)
    gateway = IPv4Address(vm.gateway)
    network = address.network
    require(
        str(address) == vm.address
        and str(gateway) == vm.gateway
        and gateway in network
        and len(
            {network.network_address, network.broadcast_address, gateway, address.ip}
        )
        == 4,
        "address or gateway",
    )
    require(isinstance(vm.dns, tuple) and 1 <= len(vm.dns) <= 3, "dns")
    require(all(str(IPv4Address(ip)) == ip for ip in vm.dns), "dns")
    require(public_key(vm.ssh_key) == vm.ssh_key, "canonical SSH public key")
