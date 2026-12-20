"""Validate the complete allocation set before resolving any credentials."""

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass, fields
from ipaddress import IPv4Address, IPv4Interface

from .errors import ConfigurationError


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


def identity(target):
    allocation = asdict(target)
    # An externally attached volume can be declared after the original clone.
    allocation.pop("external_scsi1", None)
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


def allocations(cloud):
    try:
        return _allocations(cloud)
    except ConfigurationError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise ConfigurationError("invalid cloud allocation fields") from None


def _allocations(cloud):
    require(set(cloud) == {"templates", "vms"}, "sections")
    targets = {}
    ids, addresses = set(), set()
    for cls, section in ((Template, "templates"), (VM, "vms")):
        for key, entry in cloud[section].items():
            label(key, "name", r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
            require(isinstance(entry, dict), "entry")
            if cls is VM:
                # Operational policy can change without replacing the VM.
                entry = dict(entry)
                if "operations" in entry:
                    require(isinstance(entry.pop("operations"), dict), "operations")
                if "external_scsi1" in entry:
                    label(
                        entry["external_scsi1"],
                        "external_scsi1",
                        r"[A-Za-z][A-Za-z0-9_-]*:[A-Za-z0-9_./-]+",
                    )
                else:
                    entry["external_scsi1"] = None
            require(set(entry) == {f.name for f in fields(cls)} - {"name"}, "keys")
            vmid = number(entry["vmid"], 100, 999999999, "vmid")
            require(key not in targets and vmid not in ids, "duplicate name or VMID")
            ids.add(vmid)
            if cls is Template:
                targets[key] = Template(
                    key,
                    vmid,
                    label(entry["node"], "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}"),
                    label(entry["storage"], "storage"),
                    label(entry["import_storage"], "import_storage"),
                    number(entry["release"], 40, 999, "release"),
                    label(entry["build"], "build", r"\d{1,3}\.\d{1,3}"),
                    label(entry["sha256"], "sha256", r"[a-f0-9]{64}"),
                )
                continue
            template = targets.get(entry["template"])
            require(isinstance(template, Template), "template")
            address = IPv4Interface(entry["address"])
            gateway = IPv4Address(entry["gateway"])
            network = address.network
            require(
                str(address) == entry["address"]
                and str(gateway) == entry["gateway"]
                and gateway in network
                and len(
                    {
                        network.network_address,
                        network.broadcast_address,
                        gateway,
                        address.ip,
                    }
                )
                == 4
                and address.ip not in addresses,
                "address or gateway",
            )
            addresses.add(address.ip)
            dns = entry["dns"]
            require(isinstance(dns, list) and 1 <= len(dns) <= 3, "dns")
            require(all(str(IPv4Address(ip)) == ip for ip in dns), "dns")
            targets[key] = VM(
                key,
                vmid,
                template,
                number(entry["cores"], 1, 128, "cores"),
                number(entry["memory_mib"], 1024, 1048576, "memory_mib"),
                number(entry["disk_gib"], 5, 65536, "disk_gib"),
                label(entry["bridge"], "bridge", r"[A-Za-z][A-Za-z0-9_-]{0,14}"),
                str(address),
                str(gateway),
                tuple(dns),
                public_key(entry["ssh_key"]),
                entry["external_scsi1"],
            )
    return targets
