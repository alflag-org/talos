"""Proxmox create-only operations. Re-read the cluster on every invocation."""

import re
import time
from urllib.parse import quote, unquote

from .cloud import VM, Template, identity
from .errors import SynchronizationError
from .proxmox import disk_mb, normalize_guest, positive, properties, text


def check(condition, message):
    if not condition:
        raise SynchronizationError(message)


def status(api, scope):
    cluster = [c for c in api.get("/cluster/status") if c["type"] == "cluster"]
    check(len(cluster) == 1 and cluster[0]["name"] == scope, "unexpected PVE cluster")
    fields = {
        "type",
        "node",
        "name",
        "vmid",
        "status",
        "template",
        "storage",
        "disk",
        "maxdisk",
        "mem",
        "maxmem",
    }
    return {
        "cluster": scope,
        "quorate": cluster[0].get("quorate") == 1,
        "resources": [
            {k: v for k, v in row.items() if k in fields} for row in api.resources()
        ],
    }


def task(api, node, path, method="POST", **data):
    upid = api.call(method, path, data=data)
    check(
        isinstance(upid, str) and upid.startswith(f"UPID:{node}:"),
        "invalid task response, inspect Proxmox before retrying",
    )
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        state = api.get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/status")
        if state["status"] == "stopped":
            check(
                state.get("exitstatus") == "OK",
                "Proxmox task failed, inspect the task log",
            )
            return
        check(state["status"] == "running", "unexpected Proxmox task status")
        time.sleep(2)
    raise SynchronizationError("task timed out, verify completion before retrying")


def match(guests, target, node):
    matches = [
        g
        for g in guests
        if g["vmid"] == target.vmid or g.get("name", "").lower() == target.name
    ]
    if not matches:
        return False
    row = matches[0]
    check(
        len(matches) == 1
        and row["type"] == "qemu"
        and row["node"] == node
        and row["vmid"] == target.vmid
        and row.get("name") == target.name,
        "VMID, name or node conflict",
    )
    return True


def check_conflicts(api, guests, target):
    address = target.address.split("/")[0] if isinstance(target, VM) else None
    for row in guests:
        kind, vmid = row["type"], positive(row["vmid"])
        if vmid == target.vmid:
            continue
        node = quote(text(row["node"]), safe="")
        for current in (1, 0):
            conf = api.get(f"/nodes/{node}/{kind}/{vmid}/config", current=current)
            for key, value in conf.items():
                if address and re.fullmatch(r"(?:ipconfig|net)\d+", key):
                    ip = properties(value).get("ip", "").split("/")[0]
                    check(
                        ip != address, f"IPv4 address already assigned to {kind} {vmid}"
                    )
            name = conf.get("name", conf.get("hostname", ""))
            check(name.lower() != target.name, "guest name conflict")


def volume(config, key):
    disk = properties(config.get(key))
    return disk.get("file", disk.get("volume", ""))


def verify(api, target, image, *, creating=False):
    path = f"/nodes/{image.node}/qemu/{target.vmid}"
    config = api.get(path + "/config", current=1)
    pending = api.get(path + "/pending")
    check(
        isinstance(pending, list)
        and not any("pending" in e or e.get("delete") for e in pending)
        and not config.get("lock")
        and config.get("digest"),
        "guest has pending changes, a lock or no digest",
    )
    check(
        config.get("name") == target.name
        and config.get("description", "").strip() == identity(target)
        and config.get("template", 0)
        == int(isinstance(target, Template) and not creating)
        and config.get("ostype") == "l26"
        and config.get("serial0") == "socket"
        and config.get("vga") == "serial0"
        and config.get("scsihw") == "virtio-scsi-pci"
        and config.get("boot") == "order=scsi0"
        and str(config.get("agent")) in {"1", "enabled=1"}
        and volume(config, "scsi0").startswith(image.storage + ":")
        and properties(config["scsi0"]).get("media", "disk") == "disk"
        and volume(config, "ide2").startswith(image.storage + ":")
        and "cloudinit" in volume(config, "ide2")
        and disk_mb("qemu", config)
        and not any(
            k in config for k in ("args", "cicustom", "cipassword", "hookscript")
        )
        and not any(
            re.fullmatch(r"(?:ide|scsi|sata|virtio|net|ipconfig)\d+", k)
            and k not in {"scsi0", "ide2", "net0", "ipconfig0"}
            for k in config
        ),
        "guest identity or disk configuration differs, refusing to adopt or change it",
    )
    if creating or isinstance(target, Template):
        check(
            not any(k in config for k in ("net0", "ipconfig0", "sshkeys", "ciuser"))
            and not config.get("onboot"),
            "expected a clean offline image",
        )
    else:
        guest = normalize_guest(
            {"type": "qemu", "vmid": target.vmid, "node": image.node}, config
        )
        nic = properties(config.get("net0"))
        check(
            guest.vcpu == target.cores
            and guest.memory_mb == target.memory_mib
            and guest.disk_mb == target.disk_gib * 1024
            and "virtio" in nic
            and nic.get("bridge") == target.bridge
            and not set(nic).intersection({"tag", "trunks", "link_down"})
            and properties(config.get("ipconfig0"))
            == {"ip": target.address, "gw": target.gateway}
            and config.get("nameserver", "").split() == list(target.dns)
            and config.get("ciuser") == "ops"
            and config.get("ciupgrade") in (0, "0")
            and config.get("onboot") in (1, "1")
            and unquote(config.get("sshkeys", "")).strip() == target.ssh_key,
            "existing VM configuration differs, manual review required",
        )
    if creating:
        check(
            api.get(path + "/status/current")["status"] == "stopped",
            "guest is not stopped",
        )
    return config


def capacity(stores, name, content, size):
    matches = [s for s in stores if s["storage"] == name]
    check(
        len(matches) == 1
        and matches[0].get("active") in (1, "1")
        and content in matches[0]["content"].split(",")
        and matches[0].get("avail", 0) >= size,
        f"check {name} storage, content type and free space",
    )


def create_template(api, image, root, filename):
    node = image.node
    task(
        api,
        node,
        f"{root}/storage/{image.import_storage}/download-url",
        content="import",
        filename=filename,
        url=image.url,
        checksum=image.sha256,
        **{"checksum-algorithm": "sha256", "verify-certificates": 1},
    )
    task(
        api,
        node,
        root + "/qemu",
        vmid=image.vmid,
        name=image.name,
        description=identity(image),
        ostype="l26",
        scsihw="virtio-scsi-pci",
        scsi0=f"{image.storage}:0,import-from={image.import_storage}:import/{filename}",
        ide2=f"{image.storage}:cloudinit",
        boot="order=scsi0",
        agent=1,
        serial0="socket",
        vga="serial0",
    )
    verify(api, image, image, creating=True)
    task(api, node, f"{root}/qemu/{image.vmid}/template")
    verify(api, image, image)


def clone(api, scope, vm, root):
    image = vm.template
    task(
        api,
        image.node,
        f"{root}/qemu/{image.vmid}/clone",
        newid=vm.vmid,
        name=vm.name,
        description=identity(vm),
        full=1,
        storage=image.storage,
    )
    path = f"{root}/qemu/{vm.vmid}"
    config = verify(api, vm, image, creating=True)
    if disk_mb("qemu", config) < vm.disk_gib * 1024:
        task(
            api,
            image.node,
            path + "/resize",
            "PUT",
            disk="scsi0",
            size=f"{vm.disk_gib}G",
            digest=config["digest"],
        )
        config = verify(api, vm, image, creating=True)
    check(disk_mb("qemu", config) == vm.disk_gib * 1024, "unexpected cloned disk size")
    data = {
        "digest": config["digest"],
        "cores": vm.cores,
        "memory": vm.memory_mib,
        "net0": f"virtio,bridge={vm.bridge}",
        "ipconfig0": f"ip={vm.address},gw={vm.gateway}",
        "nameserver": " ".join(vm.dns),
        "ciuser": "ops",
        "ciupgrade": 0,
        "sshkeys": quote(vm.ssh_key, safe=""),
        "onboot": 1,
    }
    # A full clone can take minutes. Check new reservations before attaching its NIC.
    current = status(api, scope)
    check(current["quorate"], "cluster lost quorum during clone")
    guests = [r for r in current["resources"] if r["type"] in ("lxc", "qemu")]
    check(match(guests, vm, image.node), "new VM is no longer visible")
    check_conflicts(api, guests, vm)
    result = api.call("PUT", path + "/config", data=data)
    check(result is None, "unexpected configuration response")
    verify(api, vm, image)
    task(api, image.node, path + "/status/start")
    check(api.get(path + "/status/current")["status"] == "running", "VM did not start")


def provision(api, scope, target, apply, emit):
    image = target if isinstance(target, Template) else target.template
    cluster = status(api, scope)
    rows = cluster["resources"]
    check(cluster["quorate"], "cluster has no quorum")
    check(
        [r["status"] for r in rows if r["type"] == "node" and r["node"] == image.node]
        == ["online"],
        "target node is missing or offline",
    )
    guests = [r for r in rows if r["type"] in ("lxc", "qemu")]
    exists = match(guests, target, image.node)
    label = f"{target.name} ({image.node}/{target.vmid})"
    check_conflicts(api, guests, target)
    if exists:
        verify(api, target, image)
        emit(f"UNCHANGED {label}")
        return
    root = f"/nodes/{image.node}"
    stores = api.get(root + "/storage")
    if isinstance(target, Template):
        capacity(stores, image.storage, "images", 5 * 1024**3)
        capacity(stores, image.import_storage, "import", 1024**3)
        filename = f"fedora-{image.vmid}-{image.sha256}.qcow2"
        content = api.get(
            f"{root}/storage/{image.import_storage}/content", content="import"
        )
        check(
            not any(row["volid"].endswith("/" + filename) for row in content),
            "import already present, inspect the previous operation",
        )
        emit(
            f"CREATE template {label} {image.url} sha256={image.sha256} storage={image.storage}"
        )
        if apply:
            create_template(api, image, root, filename)
    else:
        check(match(guests, image, image.node), "create the selected template first")
        config = verify(api, image, image)
        check(
            disk_mb("qemu", config) <= target.disk_gib * 1024,
            "cannot shrink template disk",
        )
        capacity(stores, image.storage, "images", target.disk_gib * 1024**3)
        networks = api.get(root + "/network", type="any_bridge")
        check(
            any(
                n["iface"] == target.bridge and n.get("active") in (1, "1")
                for n in networks
            ),
            "active bridge or VNet required",
        )
        emit(
            f"CREATE VM {label} from {image.name} on {image.storage} "
            f"{target.cores} cores {target.memory_mib} MiB {target.disk_gib} GiB "
            f"{target.bridge} {target.address} gateway={target.gateway} DNS={','.join(target.dns)}"
        )
        if apply:
            clone(api, scope, target, root)
    if apply:
        emit(f"CREATED {label}")
