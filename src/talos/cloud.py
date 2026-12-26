"""Validate the complete allocation set before resolving any credentials."""

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from ipaddress import IPv4Address, IPv4Interface
from uuid import UUID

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


@dataclass(frozen=True, kw_only=True)
class DataDisk(BootDisk):
    """An ordered SCSI data device. A pinned ID is never an allocation request."""

    storage: str
    size_gib: int
    serial: str
    retain: bool = True
    volume_id: str | None = None

    def __post_init__(self):
        super().__post_init__()
        label(self.serial, "data disk serial", r"[A-Za-z0-9._-]{1,20}")
        validate_storage(self)


@dataclass(frozen=True, kw_only=True)
class MountPoint:
    """A Proxmox-managed container volume, never a host bind mount."""

    storage: str
    size_gib: int
    path: str
    retain: bool = True
    volume_id: str | None = None

    def __post_init__(self):
        validate_storage(self)
        label(self.path, "mount path", r"(?:/[a-zA-Z0-9_][-a-zA-Z0-9_.]*)+")
        require(
            self.path.split("/")[1] in {"srv", "mnt", "opt", "data", "var"}
            and self.path
            not in {"/srv", "/mnt", "/opt", "/var", "/var/lib", "/var/log"},
            "unsafe mount point",
        )


def validate_storage(disk):
    label(disk.storage, "storage")
    number(disk.size_gib, 1, 65536, "volume size")
    require(type(disk.retain) is bool, "volume retention")
    validate_volume_id(disk.storage, disk.volume_id)


def validate_volume_id(storage, volume):
    if volume is not None:
        label(volume, "volume ID", re.escape(storage) + r":[A-Za-z0-9_./-]+")
        require(".." not in volume, "volume ID")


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
    mac: str | None = None
    data_disks: tuple[DataDisk, ...] = ()
    expected_root_volume: str | None = None
    expected_machine_id: str | None = None
    root_storage: str | None = None

    @property
    def storage(self) -> str:
        return self.template.storage if self.root_storage is None else self.root_storage


def identity(target):
    allocation = asdict(target)
    if isinstance(target, VM) and target.storage == target.template.storage:
        allocation.pop("root_storage")
    # An externally attached volume can be declared after the original clone.
    if allocation.pop("external_scsi1", None):
        # Existing VMs can start checking flags on the same retained volume.
        allocation.pop("data_disks", None)
    allocation.pop("expected_root_volume", None)
    allocation.pop("expected_machine_id", None)
    # Tuning the same disk must not reassign the VM or change its ownership marker.
    allocation.pop("boot_disk", None)
    for field in ("data_disks", "mounts"):
        if not allocation.get(field):
            allocation.pop(field, None)
            continue
        # The volume IDs are unknown at reservation time and pinned after first boot.
        for disk in allocation[field]:
            for prop in ("volume_id", "iothread", "discard", "ssd"):
                disk.pop(prop, None)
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
    label(vm.storage, "root storage")
    validate_volume_id(vm.storage, vm.expected_root_volume)
    if vm.expected_machine_id is not None:
        uid = UUID(vm.expected_machine_id)
        require(uid.int and str(uid) == vm.expected_machine_id, "VM identity")
    if vm.mac is not None:
        label(vm.mac, "unicast MAC", r"[0-9a-f][26ae](?::[0-9a-f]{2}){5}")
    require(
        isinstance(vm.data_disks, tuple)
        and len(vm.data_disks) <= 30
        and all(isinstance(d, DataDisk) for d in vm.data_disks)
        and len({d.serial for d in vm.data_disks}) == len(vm.data_disks)
        and (
            not vm.external_scsi1
            or not vm.data_disks
            or (
                len(vm.data_disks) == 1
                and vm.data_disks[0].volume_id == vm.external_scsi1
                and vm.data_disks[0].retain
            )
        ),
        "data disks",
    )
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
