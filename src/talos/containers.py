"""Create verified Fedora containers and stage replacements."""

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .cloud import identity, label, number, validate_network
from .container_images import ContainerImageRecipe
from .errors import ConfigurationError, check
from .guests import capacity, check_conflicts, cluster_guests, task
from .proxmox import properties


@dataclass(frozen=True, kw_only=True)
class Container:
    name: str
    vmid: int
    node: str
    storage: str
    template_storage: str
    archive: str | None = None
    sha256: str | None = None
    image: str | None = None
    mac: str | None = None
    cores: int
    memory_mib: int
    disk_gib: int
    bridge: str
    address: str
    gateway: str
    vlan_id: int
    dns: tuple[str, ...]
    ssh_key: str

    def __post_init__(self):
        label(self.node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
        label(self.storage, "storage")
        label(self.template_storage, "template storage")
        if self.image is not None:
            label(self.image, "image")
            if self.archive is not None or self.sha256 is not None:
                raise ConfigurationError("ambiguous container template")
        else:
            if (
                not self.archive
                or not Path(self.archive).is_absolute()
                or self.mac is not None
            ):
                raise ConfigurationError("expected absolute staging archive path")
            label(self.sha256, "sha256", r"[0-9a-f]{64}")
        if self.mac is not None:
            label(self.mac, "unicast MAC", r"[0-9a-f][26ae](?::[0-9a-f]{2}){5}")
        number(self.cores, 1, 128, "cores")
        number(self.memory_mib, 512, 1048576, "memory_mib")
        number(self.disk_gib, 5, 65536, "disk_gib")
        number(self.vlan_id, 1, 4094, "vlan_id")
        validate_network(self)


def reserve(api, scope, ct):
    guests = cluster_guests(api, scope, ct)
    check(all(g["vmid"] != ct.vmid for g in guests), "CTID already allocated")
    check_conflicts(api, guests, ct)
    root = f"/nodes/{ct.node}"
    stores = api.get(root + "/storage")
    capacity(stores, ct.storage, "rootdir", ct.disk_gib * 1024**3)
    if not ct.image:
        capacity(stores, ct.template_storage, "vztmpl", 1024**3)
    check(
        any(
            n["iface"] == ct.bridge
            and n.get("active") in (1, "1")
            and n.get("bridge_vlan_aware") in (1, "1")
            for n in api.get(root + "/network", type="any_bridge")
        ),
        "active VLAN-aware bridge required",
    )


def verify(config, ct):
    net = properties(config.get("net0"))
    disk = properties(config.get("rootfs"))
    check(
        not config.get("lock")
        and config.get("hostname") == ct.name
        and config.get("description", "").strip() == identity(ct)
        and config.get("unprivileged") == 1
        and config.get("features") == "nesting=1"
        and config.get("ostype") == "fedora"
        and config.get("cores") == ct.cores
        and config.get("memory") == ct.memory_mib
        and int(config.get("onboot", 0)) == int(bool(ct.mac))
        and disk.get("volume", "").startswith(ct.storage + ":")
        and disk.get("size") == f"{ct.disk_gib}G"
        and config.get("nameserver", "").split() == list(ct.dns)
        and net.get("bridge") == ct.bridge
        and net.get("tag") == str(ct.vlan_id)
        and net.get("ip") == ct.address
        and net.get("gw") == ct.gateway
        and net.get("firewall") == "1"
        and net.get("hwaddr")
        and (not ct.mac or net["hwaddr"].lower() == ct.mac)
        and not any(
            k.startswith(("mp", "dev", "lxc.")) or (k.startswith("net") and k != "net0")
            for k in config
        ),
        "unexpected LXC configuration, inspect before starting",
    )


def stage(run, api, scope, ct):
    root = f"/nodes/{ct.node}"
    storage = f"{root}/storage/{ct.template_storage}"
    # A cached file name alone does not prove the downloaded bytes matched the pin.
    filename = f"{identity(ct)}.tar.gz"
    volume = f"{ct.template_storage}:vztmpl/{filename}"
    with run.step("placement.lxc"):
        reserve(api, scope, ct)
        check(
            all(
                r["volid"] != volume
                for r in api.get(storage + "/content", content="vztmpl")
            ),
            "staging archive already exists, inspect previous attempt",
        )
    with run.step("image.upload"), Path(ct.archive).open("rb") as stream:
        check(
            hashlib.file_digest(stream, "sha256").hexdigest() == ct.sha256,
            "unexpected container archive",
        )
        stream.seek(0)
        run.write(
            "upload verified Fedora rootfs",
            task,
            api,
            ct.node,
            storage + "/upload",
            content="vztmpl",
            files={"filename": (filename, stream, "application/octet-stream")},
            checksum=ct.sha256,
            **{"checksum-algorithm": "sha256"},
        )
    launch(run, api, scope, ct, volume)


def launch(run, api, scope, ct, volume):
    root = f"/nodes/{ct.node}"
    net = f"name=eth0,bridge={ct.bridge},firewall=1,gw={ct.gateway},ip={ct.address},tag={ct.vlan_id},type=veth"
    if ct.mac:
        net += f",hwaddr={ct.mac}"
    with run.step("infra.lxc"):
        reserve(api, scope, ct)
        run.write(
            f"create {ct.name} CTID={ct.vmid} {ct.address}",
            task,
            api,
            ct.node,
            root + "/lxc",
            vmid=ct.vmid,
            hostname=ct.name,
            description=identity(ct),
            ostemplate=volume,
            ostype="fedora",
            unprivileged=1,
            # Fedora systemd requires a nested cgroup hierarchy on Proxmox.
            features="nesting=1",
            onboot=int(bool(ct.mac)),
            start=0,
            rootfs=f"{ct.storage}:{ct.disk_gib}",
            memory=ct.memory_mib,
            cores=ct.cores,
            net0=net,
            nameserver=" ".join(ct.dns),
            **{"ssh-public-keys": ct.ssh_key},
        )
    first_boot(run, api, ct)


def first_boot(run, api, ct):
    path = f"/nodes/{ct.node}/lxc/{ct.vmid}"
    with run.step("infra.first-boot"):
        verify(api.get(path + "/config", current=1), ct)
        verify(api.get(path + "/config"), ct)
        check(
            api.get(path + "/status/current")["status"] == "stopped",
            "expected stopped container",
        )
        run.write("first boot", task, api, ct.node, path + "/status/start")
        check(
            api.get(path + "/status/current")["status"] == "running",
            "container did not start",
        )


def create(run, api, provider, ct):
    """Only resume an interrupted allocation with its exact MAC and configuration."""
    scope = provider.scope
    path = f"/nodes/{ct.node}/lxc/{ct.vmid}"
    guests = cluster_guests(api, scope, ct)
    matches = [
        r
        for r in guests
        if r["vmid"] == ct.vmid or r.get("name", "").lower() == ct.name
    ]
    if matches:
        check(
            ct.mac
            and len(matches) == 1
            and matches[0]["type"] == "lxc"
            and matches[0]["node"] == ct.node
            and matches[0]["vmid"] == ct.vmid
            and matches[0].get("name") == ct.name,
            "container identity conflict",
        )
        verify(api.get(path + "/config", current=1), ct)
        verify(api.get(path + "/config"), ct)
        check_conflicts(api, guests, ct)
        state = api.get(path + "/status/current")["status"]
        check(state in ("running", "stopped"), "unexpected container state")
        with run.step("allocation.resume"):
            provider.container_allocation("resume", ct)
        if state == "stopped":
            first_boot(run, api, ct)
    else:
        image = next(i for i in provider.container_images if i.name == ct.image)
        recipe = ContainerImageRecipe(provider, image, api)
        with run.step("placement.lxc"):
            reserve(api, scope, ct)
            check(
                recipe.inspect()["state"] == "ready",
                f"run image-ctl create {ct.image} first",
            )
        if ct.mac:
            with run.step("allocation.reserve"):
                run.write(
                    "reserve container address",
                    provider.container_allocation,
                    "reserve",
                    ct,
                )
        check(recipe.inspect()["state"] == "ready", "container image changed")
        launch(run, api, scope, ct, recipe.volume)
    if ct.mac:
        with run.step("allocation.bind"):
            verify(api.get(path + "/config", current=1), ct)
            verify(api.get(path + "/config"), ct)
            check(
                api.get(path + "/status/current")["status"] == "running",
                "container is not running",
            )
            run.write(
                "bind verified container", provider.container_allocation, "bind", ct
            )
        run.emit(
            f"READY {ct.name} CTID={ct.vmid}; verify the SSH host key before provisioning"
        )
