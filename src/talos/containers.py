"""Create verified Fedora containers and stage replacements."""

import hashlib
import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Interface
from pathlib import Path

from .cloud import (
    MountPoint,
    identity,
    label,
    number,
    require,
    validate_network,
    validate_volume_id,
)
from .container_images import ContainerImageRecipe
from .errors import ConfigurationError, check
from .guests import (
    capacity,
    check_conflicts,
    cluster_guests,
    storage_volumes,
    task,
    wait_for_guest,
)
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
    mounts: tuple[MountPoint, ...] = ()
    expected_root_volume: str | None = None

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
        validate_mounts(self.mounts)
        validate_volume_id(self.storage, self.expected_root_volume)
        require(not self.mounts or self.mac, "mounts require a managed guest")


def validate_mounts(mounts):
    require(
        isinstance(mounts, tuple)
        and len(mounts) <= 256
        and all(isinstance(m, MountPoint) for m in mounts),
        "container mount points",
    )
    for index, mount in enumerate(mounts):
        for other in mounts[:index]:
            require(
                not (
                    (mount.path + "/").startswith(other.path + "/")
                    or (other.path + "/").startswith(mount.path + "/")
                ),
                "overlapping mount paths",
            )


def mount_volumes(cfg, ct):
    keys = {f"mp{i}" for i in range(len(ct.mounts))}
    check(
        keys == {k for k in cfg if k.startswith("mp")},
        "unexpected container mount point",
    )
    root = properties(cfg.get("rootfs")).get("volume")
    check(
        not ct.expected_root_volume or root == ct.expected_root_volume,
        "container root volume differs",
    )
    result = {"rootfs": root}
    for i, mount in enumerate(ct.mounts):
        key = f"mp{i}"
        drive = properties(cfg[key])
        vol = drive.get("volume", "")
        check(
            vol.startswith(mount.storage + ":")
            and (mount.volume_id is None or vol == mount.volume_id)
            and vol not in result.values()
            and drive.get("mp") == mount.path
            and drive.get("size") == f"{mount.size_gib}G"
            and not set(drive).intersection({"shared", "ro", "mountoptions", "quota"}),
            "container data volume differs",
        )
        result[key] = vol
    return tuple(result.items())


def reserve(api, scope, ct):
    guests = cluster_guests(api, scope, ct)
    check(all(g["vmid"] != ct.vmid for g in guests), "CTID already allocated")
    check(not ct.expected_root_volume, "bound container is missing")
    check_conflicts(api, guests, ct)
    root = f"/nodes/{ct.node}"
    stores = api.get(root + "/storage")
    needed = {ct.storage: ct.disk_gib}
    for mount in ct.mounts:
        check(not mount.volume_id, "existing mount requires its original container")
        needed[mount.storage] = needed.get(mount.storage, 0) + mount.size_gib
    for store, gib in needed.items():
        capacity(stores, store, "rootdir", gib * 1024**3)
    if ct.mac:
        check(
            not storage_volumes(api, ct.node, ct.vmid, needed),
            "unexpected existing container volumes",
        )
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
    mount_volumes(config, ct)
    check(
        not config.get("lock")
        and "deprecated" not in config.get("tags", "").lower()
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
            k.startswith(("dev", "lxc.", "unused"))
            or (k.startswith("net") and k != "net0")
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
            **{
                f"mp{i}": f"{m.storage}:{m.size_gib},mp={m.path}"
                for i, m in enumerate(ct.mounts)
            },
        )
        wait_for_guest(run, api, scope, ct, "lxc")
    first_boot(run, api, ct)


def first_boot(run, api, ct):
    path = f"/nodes/{ct.node}/lxc/{ct.vmid}"
    with run.step("infra.first-boot"):
        config = api.get(path + "/config", current=1)
        verify(config, ct)
        verify(api.get(path + "/config"), ct)
        if ct.mac:
            check(
                storage_volumes(
                    api, ct.node, ct.vmid, {ct.storage, *(m.storage for m in ct.mounts)}
                )
                == sorted(dict(mount_volumes(config, ct)).values()),
                "unexpected container storage before first boot",
            )
        check(
            api.get(path + "/status/current")["status"] == "stopped",
            "expected stopped container",
        )
        run.write("first boot", task, api, ct.node, path + "/status/start")
        check(
            api.get(path + "/status/current")["status"] == "running",
            "container did not start",
        )


def create(run, api, provider, ct, *, before_clone=None):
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
        if before_clone:
            before_clone()
            recipe.create(run)
        else:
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
        if before_clone is None:
            run.emit(
                f"CREATED {ct.name} CTID={ct.vmid}; verify the SSH host key before provisioning"
            )


@dataclass(frozen=True, kw_only=True)
class RegisteredContainer:
    """Inventory identity for power operations independent of the current build recipe."""

    name: str
    node: str
    vmid: int
    address: str
    mac: str
    bridge: str
    vlan_id: int
    storage: str
    mounts: tuple[MountPoint, ...] = ()
    expected_root_volume: str | None = None
    image = None

    def __post_init__(self):
        label(self.node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
        label(self.storage, "storage")
        label(self.bridge, "bridge", r"[a-zA-Z][a-zA-Z0-9_.-]{0,14}")
        label(self.mac, "unicast MAC", r"[0-9a-f][02468ace](?::[0-9a-f]{2}){5}")
        number(self.vlan_id, 1, 4094, "vlan_id")
        require(str(IPv4Interface(self.address)) == self.address, "container address")
        validate_mounts(self.mounts)
        validate_volume_id(self.storage, self.expected_root_volume)
        require(all(m.volume_id for m in self.mounts), "registered mount identity")


def observe(api, provider, ct, *, deleting=False):
    guests = cluster_guests(api, provider.scope, ct)
    rows = [
        r
        for r in guests
        if r["vmid"] == ct.vmid or r.get("name", "").lower() == ct.name
    ]
    if not rows and deleting:
        check_conflicts(api, guests, ct)
        return None
    check(
        len(rows) == 1
        and rows[0]["type"] == "lxc"
        and rows[0]["node"] == ct.node
        and rows[0]["vmid"] == ct.vmid
        and rows[0].get("name") == ct.name,
        "registered container is missing or has a conflicting identity",
    )
    path = f"/nodes/{ct.node}/lxc/{ct.vmid}"
    cfg = api.get(path + "/config", current=1)
    pending = api.get(path + "/pending")
    check(
        isinstance(pending, list)
        and not any("pending" in r or r.get("delete") for r in pending)
        and not cfg.get("lock")
        and "deprecated" not in cfg.get("tags", "").lower()
        and cfg.get("digest")
        and not cfg.get("template"),
        "container is locked, pending changes or missing a digest",
    )
    net = properties(cfg.get("net0"))
    root = properties(cfg.get("rootfs")).get("volume")
    marker = cfg.get("description", "").strip()
    volumes = mount_volumes(cfg, ct)
    if isinstance(ct, Container):
        verify(cfg, ct)
    check(
        cfg.get("hostname") == ct.name
        and cfg.get("ostype") == "fedora"
        and cfg.get("unprivileged") == 1
        and re.fullmatch(r"talos-[0-9a-f]{64}", marker)
        and net.get("ip") == ct.address
        and net.get("hwaddr", "").lower() == ct.mac
        and net.get("bridge") == ct.bridge
        and net.get("tag") == str(ct.vlan_id)
        and net.get("name") == "eth0"
        and net.get("type") == "veth"
        and net.get("firewall") == "1"
        and (
            root == ct.expected_root_volume
            if ct.expected_root_volume
            else re.fullmatch(
                re.escape(ct.storage)
                + rf":(?:{ct.vmid}/)?(?:vm|subvol)-{ct.vmid}-disk-0(?:\.raw)?",
                root or "",
            )
        )
        and not any(
            k.startswith(("dev", "lxc.")) or (k.startswith("net") and k != "net0")
            for k in cfg
        ),
        "unexpected container identity, network or disk",
    )
    state = api.get(path + "/status/current")["status"]
    check(state in ("stopped", "running"), "unexpected container power state")
    if deleting:
        check(
            all(not m.retain and m.volume_id for m in ct.mounts),
            "retained or unpinned guest volumes",
        )
        check(state == "stopped", "stop the container before deletion")
        check(
            not cfg.get("protection")
            and not any(k.startswith("unused") for k in cfg)
            and [r["name"] for r in api.get(path + "/snapshot")] == ["current"],
            "protected container, extra disks or snapshots require inspection",
        )
        check(
            not check_conflicts(api, guests, ct, dict(volumes).values()),
            "container disk is referenced",
        )
    return dict(
        state=state, marker=marker, rootfs=root, digest=cfg["digest"], volumes=volumes
    )


class ContainerGuest:
    """Use the host lifecycle for registered recipes, including post-boot checks."""

    def __init__(self, api, provider, ct):
        self.api = api
        self.provider = provider
        self.ct = ct
        self.mac = ct.mac
        self.volumes = ()

    def prepare(self, run, *, enroll, before_clone):
        check(not enroll, "implicit container admission is unsupported")
        create(run, self.api, self.provider, self.ct, before_clone=before_clone)

    def identity(self, *, running=False, expected=None):
        ct = self.ct
        data = observe(self.api, self.provider, ct)
        target = f"{self.provider.scope}/{ct.node}/{ct.vmid}/lxc:{ct.mac}"
        check(expected is None or target == expected, "container identity changed")
        check(
            not self.volumes or self.volumes == data["volumes"],
            "container volumes changed",
        )
        check(
            not running or data["state"] == "running",
            "container is stopped, use host-ctl start",
        )
        self.volumes = data["volumes"]
        return target

    def finish_admission(self, run, expected):
        """Containers do not carry an initial automatic admission marker."""


def operate(run, api, provider, ct, action, *, lifecycle=None):
    current = observe(api, provider, ct)
    if action == "status":
        result = dict(
            name=ct.name,
            ctid=ct.vmid,
            node=ct.node,
            address=ct.address,
            mac=ct.mac,
            state=current["state"],
            rootfs=current["rootfs"],
            volumes=dict(current["volumes"]),
        )
        run.emit(json.dumps(result, sort_keys=True))
        return result
    wanted, verb, options = {
        "start": ("running", "start", {}),
        "stop": ("stopped", "shutdown", dict(timeout=180, forceStop=0)),
    }[action]
    if current["state"] == wanted:
        run.emit(f"UNCHANGED {ct.name} {wanted}")
        return
    with run.step("container." + verb):
        if lifecycle:
            lifecycle.require_detached()
        provider.container_allocation("power", ct)
        check_conflicts(api, cluster_guests(api, provider.scope, ct), ct)
        check(
            observe(api, provider, ct) == current,
            "container changed before power operation",
        )
        run.write(
            f"{verb} {ct.name} CTID={ct.vmid}",
            task,
            api,
            ct.node,
            f"/nodes/{ct.node}/lxc/{ct.vmid}/status/{verb}",
            **options,
        )
        after = observe(api, provider, ct)
        check(
            after["state"] == wanted and after["marker"] == current["marker"],
            "container power change unconfirmed",
        )
    run.emit(f"{ct.name} {wanted}")


def delete(run, api, provider, ct, *, lifecycle=None):
    """Persist retirement intent before deleting the verified root volume."""

    def disks():
        return storage_volumes(
            api, ct.node, ct.vmid, {ct.storage, *(m.storage for m in ct.mounts)}
        )

    allocation = provider.container_allocation
    with run.step("container.preflight"):
        if lifecycle:
            lifecycle.require_detached()
        state = allocation("authorize", ct)
        check(state in ("bound", "deleting"), "missing container ownership")
        before = observe(api, provider, ct, deleting=True)
        check(
            before or state == "deleting", "missing container without retirement intent"
        )
        expected = sorted(dict(before["volumes"]).values()) if before else []
        check(
            disks() == expected,
            "unexpected container volumes",
        )
    if before:
        with run.step("container.delete"):
            if lifecycle:
                lifecycle.require_detached()
            if state == "bound":
                run.write("record container retirement", allocation, "begin-delete", ct)
            check(
                allocation("authorize", ct) == "deleting"
                and observe(api, provider, ct, deleting=True) == before
                and disks() == expected,
                "container changed before deletion",
            )
            run.write(
                f"delete {ct.name} CTID={ct.vmid}",
                task,
                api,
                ct.node,
                f"/nodes/{ct.node}/lxc/{ct.vmid}",
                "DELETE",
                purge=0,
                **{"destroy-unreferenced-disks": 0},
            )
    if lifecycle and lifecycle.recipe.monitoring:
        check(
            observe(api, provider, ct, deleting=True) is None and not disks(),
            "container deletion unconfirmed",
        )
        lifecycle.monitoring(
            "unregister", f"{provider.scope}/{ct.node}/{ct.vmid}/lxc:{ct.mac}"
        )
    with run.step("allocation.release"):
        check(
            observe(api, provider, ct, deleting=True) is None and not disks(),
            "container deletion unconfirmed",
        )
        run.write("release container allocation", allocation, "release", ct)
    run.emit(f"DELETED {ct.name}")
