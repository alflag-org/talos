"""Stage a fresh unprivileged Fedora container without touching an existing guest."""

from dataclasses import dataclass

from .cloud import identity, label, number, validate_network
from .guests import capacity, check, check_conflicts, cluster_guests, task
from .proxmox import properties


@dataclass(frozen=True, kw_only=True)
class Container:
    name: str
    vmid: int
    node: str
    storage: str
    template_storage: str
    release: int
    build: str
    sha512: str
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
        number(self.release, 40, 999, "release")
        label(self.build, "build", r"[0-9]{8}")
        label(self.sha512, "sha512", r"[0-9a-f]{128}")
        number(self.cores, 1, 128, "cores")
        number(self.memory_mib, 512, 1048576, "memory_mib")
        number(self.disk_gib, 5, 65536, "disk_gib")
        number(self.vlan_id, 1, 4094, "vlan_id")
        validate_network(self)

    @property
    def template(self):
        return f"fedora-{self.release}-default_{self.build}_amd64.tar.xz"


def reserve(api, scope, ct):
    guests = cluster_guests(api, scope, ct)
    check(all(g["vmid"] != ct.vmid for g in guests), "CTID already allocated")
    check_conflicts(api, guests, ct)
    root = f"/nodes/{ct.node}"
    stores = api.get(root + "/storage")
    capacity(stores, ct.storage, "rootdir", ct.disk_gib * 1024**3)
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
        and config.get("ostype") == "fedora"
        and config.get("cores") == ct.cores
        and config.get("memory") == ct.memory_mib
        and not int(config.get("onboot", 0))
        and disk.get("volume", "").startswith(ct.storage + ":")
        and disk.get("size") == f"{ct.disk_gib}G"
        and config.get("nameserver", "").split() == list(ct.dns)
        and net.get("bridge") == ct.bridge
        and net.get("tag") == str(ct.vlan_id)
        and net.get("ip") == ct.address
        and net.get("gw") == ct.gateway
        and net.get("firewall") == "1"
        and net.get("hwaddr")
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
    filename = f"{identity(ct)}.tar.xz"
    volume = f"{ct.template_storage}:vztmpl/{filename}"
    path = f"{root}/lxc/{ct.vmid}"
    with run.step("placement.lxc"):
        reserve(api, scope, ct)
        check(
            all(
                r["volid"] != volume
                for r in api.get(storage + "/content", content="vztmpl")
            ),
            "staging archive already exists, inspect previous attempt",
        )
    with run.step("image.download"):
        run.write(
            f"verify {ct.template}",
            task,
            api,
            ct.node,
            storage + "/download-url",
            content="vztmpl",
            filename=filename,
            url=f"https://download.proxmox.com/images/system/{ct.template}",
            checksum=ct.sha512,
            **{"checksum-algorithm": "sha512", "verify-certificates": 1},
        )
    with run.step("infra.lxc"):
        reserve(api, scope, ct)
        run.write(
            f"stage {ct.name} CTID={ct.vmid} {ct.address}",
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
            onboot=0,
            start=0,
            rootfs=f"{ct.storage}:{ct.disk_gib}",
            memory=ct.memory_mib,
            cores=ct.cores,
            net0=f"name=eth0,bridge={ct.bridge},firewall=1,gw={ct.gateway},ip={ct.address},tag={ct.vlan_id},type=veth",
            nameserver=" ".join(ct.dns),
            **{"ssh-public-keys": ct.ssh_key},
        )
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
