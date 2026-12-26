"""Proxmox resources. Observe identities, locks and live configuration for each operation."""

import re
import time
from urllib.parse import quote, unquote
from uuid import UUID

from .cloud import VM, Template, identity, label
from .errors import OperationError, check
from .proxmox import (
    boot_disk_mib,
    cpu_count,
    memory_mib,
    node_name,
    positive,
    properties,
)


def task(api, node, path, method="POST", *, files=None, **data):
    options = {"params": data} if method == "DELETE" else {"data": data}
    if files:
        options["files"] = files
    upid = api.call(method, path, **options)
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
    raise OperationError("task timed out, verify completion before retrying")


def match(guests, target, node, *, kind="qemu", creating=False):
    matches = [
        g
        for g in guests
        if g["vmid"] == target.vmid or (g.get("name") or "").lower() == target.name
    ]
    if not matches:
        return False
    row = matches[0]
    check(
        len(matches) == 1
        and row["type"] == kind
        and row["node"] == node
        and row["vmid"] == target.vmid
        and (creating or row.get("name") == target.name),
        "VMID, name or node conflict",
    )
    return row.get("name") == target.name


def wait_for_guest(run, api, scope, target, kind):
    # A successful creation task can precede the cluster listing or its name.
    placement = target.template if kind == "qemu" else target

    def visible():
        guests = cluster_guests(api, scope, placement)
        if not match(guests, target, placement.node, kind=kind, creating=True):
            return False
        check_conflicts(api, guests, target)
        return True

    run.wait(visible, 30)


def check_conflicts(api, guests, target, volumes=()):
    consumers = set()
    address = getattr(target, "address", "").split("/")[0]
    for row in guests:
        kind, vmid = row["type"], positive(row["vmid"])
        if vmid == target.vmid:
            continue
        node = quote(node_name(row["node"]), safe="")
        for current in (1, 0):
            conf = api.get(f"/nodes/{node}/{kind}/{vmid}/config", current=current)
            for key, value in conf.items():
                if (
                    volumes
                    and isinstance(value, str)
                    and any(v in value for v in volumes)
                ):
                    consumers.add(f"{kind}:{vmid}")
                if getattr(target, "mac", None) and re.fullmatch(r"net\d+", key):
                    check(
                        target.mac not in value.lower(),
                        "guest MAC already assigned",
                    )
                if address and re.fullmatch(r"(?:ipconfig|net)\d+", key):
                    ip = properties(value).get("ip", "").split("/")[0]
                    check(
                        ip != address, f"IPv4 address already assigned to {kind} {vmid}"
                    )
            name = conf.get("name", conf.get("hostname", ""))
            check(name.lower() != target.name, "guest name conflict")
    return sorted(consumers)


def volume(config, key):
    disk = properties(config.get(key))
    return disk.get("file", disk.get("volume", ""))


def machine_id(config):
    try:
        uid = UUID(properties(config.get("smbios1")).get("uuid"))
    except (TypeError, ValueError, AttributeError):
        raise OperationError("guest has no verifiable UUID") from None
    check(uid.int, "guest has no verifiable UUID")
    return str(uid)


def enrolling(vm, config):
    # The initial admission belongs to this exact clone, never a reused VMID.
    return f"{identity(vm)}-enrolling-{machine_id(config)}"


def disk_flags(disk):
    return {
        "discard": "on" if disk.discard else "ignore",
        "ssd": "1" if disk.ssd else "0",
        "iothread": "1" if disk.iothread else "0",
    }


def new_drive(disk):
    check(not disk.volume_id, "existing data disks require their original VM")
    return ",".join(
        [
            f"{disk.storage}:{disk.size_gib}",
            f"serial={disk.serial}",
            *(
                f"{key}={value}"
                for key, value in disk_flags(disk).items()
                if value != DISK_DEFAULTS[key]
            ),
        ]
    )


DISK_DEFAULTS = {"discard": "ignore", "ssd": "0", "iothread": "0"}


def tracks_volumes(vm):
    return (
        vm.mac is not None
        or bool(vm.data_disks)
        or vm.expected_root_volume is not None
        or vm.storage != vm.template.storage
    )


def attached_disks(config, vm):
    disks = {"scsi0": volume(config, "scsi0")}
    if vm.external_scsi1 and not vm.data_disks:
        disks["scsi1"] = volume(config, "scsi1")
    for index, disk in enumerate(vm.data_disks, 1):
        key = f"scsi{index}"
        drive = properties(config.get(key))
        vol = volume(config, key)
        check(
            ("file" in drive) != ("volume" in drive)
            and "import-from" not in drive
            and drive.get("shared", "0") == "0"
            and drive.get("ro", "0") == "0"
            and vol.startswith(disk.storage + ":")
            and (disk.volume_id is None or vol == disk.volume_id)
            and vol not in disks.values()
            and vol != volume(config, "ide2")
            and drive.get("serial") == disk.serial
            and all(
                drive.get(k, DISK_DEFAULTS[k]) == v for k, v in disk_flags(disk).items()
            )
            and boot_disk_mib({"scsi0": config[key]}) == disk.size_gib * 1024,
            "data volume identity, size or options differ",
        )
        disks[key] = vol
    return tuple(disks.items())


def boot_disk_changes(config, disk, extra=()):
    """Only replace the three managed flags on the existing boot volume."""
    changes = {}
    controller = (
        "virtio-scsi-single"
        if (disk and disk.iothread) or any(d.iothread for d in extra)
        else "virtio-scsi-pci"
    )
    if config.get("scsihw") != controller:
        changes["scsihw"] = controller
    if disk is None:
        return changes

    drive = properties(config.get("scsi0"))
    check(
        ("volume" in drive) != ("file" in drive) and "import-from" not in drive,
        "expected one existing boot volume",
    )
    flags = disk_flags(disk)
    defaults = DISK_DEFAULTS
    if any(drive.get(k, defaults[k]) != v for k, v in flags.items()):
        parts = [
            s for s in config["scsi0"].split(",") if s.partition("=")[0] not in flags
        ]
        parts.extend(f"{k}={v}" for k, v in flags.items() if v != defaults[k])
        changes["scsi0"] = ",".join(parts)
    return changes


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
    description = config.get("description", "").strip()
    expected = identity(target)
    if isinstance(target, Template):
        check(
            re.fullmatch(expected + r"-import-[1-9]\d*-[1-9]\d*", description),
            "template identity or import evidence differs",
        )
        expected = description
    else:
        check(
            target.expected_machine_id is None
            or machine_id(config) == target.expected_machine_id,
            "unexpected VM UUID",
        )
        if creating:
            expected += "-initializing"
        elif description != expected:
            expected = enrolling(target, config)
    devices = {"scsi0", "ide2", "net0", "ipconfig0"}
    if isinstance(target, VM) and target.external_scsi1:
        check(
            not creating
            and "scsi1" in config
            and volume(config, "scsi1") == target.external_scsi1
            and target.external_scsi1
            not in (volume(config, "scsi0"), volume(config, "ide2"))
            and properties(config["scsi1"]).get("media", "disk") == "disk",
            "expected the declared external data volume on scsi1",
        )
        devices.add("scsi1")
    extras = target.data_disks if isinstance(target, VM) and not creating else ()
    if extras:
        devices.update(dict(attached_disks(config, target)))
    size = boot_disk_mib(config)
    # Templates and initializing clones retain the image's original controller.
    disk = target.boot_disk if isinstance(target, VM) and not creating else None
    check(
        config.get("name") == target.name
        and description == expected
        and config.get("template", 0)
        == int(isinstance(target, Template) and not creating)
        and config.get("ostype") == "l26"
        and config.get("serial0") == "socket"
        and config.get("vga") == "serial0"
        and not boot_disk_changes(config, disk, extras)
        and "deprecated" not in config.get("tags", "").lower()
        and config.get("boot") == "order=scsi0"
        and str(config.get("agent")) in {"1", "enabled=1"}
        and volume(config, "scsi0").startswith(target.storage + ":")
        and (
            not isinstance(target, VM)
            or target.expected_root_volume is None
            or volume(config, "scsi0") == target.expected_root_volume
        )
        and volume(config, "ide2").startswith(target.storage + ":")
        and "cloudinit" in volume(config, "ide2")
        and not any(
            k in config for k in ("args", "cicustom", "cipassword", "hookscript")
        )
        and not any(
            re.fullmatch(r"(?:ide|scsi|sata|virtio|net|ipconfig)\d+", k)
            and k not in devices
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
        nic = properties(config.get("net0"))
        check(
            cpu_count(config) == target.cores
            and (target.cpu_model is None or config.get("cpu") == target.cpu_model)
            and memory_mib(config) == target.memory_mib
            and size == target.disk_gib * 1024
            and "virtio" in nic
            and (not target.mac or nic["virtio"].lower() == target.mac)
            and nic.get("bridge") == target.bridge
            and nic.get("tag") == (str(target.vlan_id) if target.vlan_id else None)
            and not set(nic).intersection({"trunks", "link_down"})
            and properties(config.get("ipconfig0"))
            == {"ip": target.address, "gw": target.gateway}
            and config.get("nameserver", "").split() == list(target.dns)
            and config.get("ciuser") == "ops"
            and config.get("ciupgrade") in (0, "0")
            and config.get("onboot") in (1, "1")
            and unquote(config.get("sshkeys", "")).strip() == target.ssh_key,
            "existing VM configuration differs, manual review required",
        )
    if creating or isinstance(target, Template):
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


def clone(run, api, scope, vm, root, resume, enroll):
    image = vm.template
    path = f"{root}/qemu/{vm.vmid}"
    with run.step("infra.clone"):
        if not resume:
            run.write(
                f"CREATE VM {vm.name} from {image.name} on {vm.storage} "
                f"{vm.cores} cores {vm.memory_mib} MiB {vm.disk_gib} GiB "
                f"{vm.bridge} {vm.address} gateway={vm.gateway} DNS={','.join(vm.dns)}",
                task,
                api,
                image.node,
                f"{root}/qemu/{image.vmid}/clone",
                newid=vm.vmid,
                name=vm.name,
                description=identity(vm) + "-initializing",
                full=1,
                storage=vm.storage,
            )
        config = verify(api, vm, image, creating=True)
    with run.step("infra.disk"):
        if boot_disk_mib(config) < vm.disk_gib * 1024:
            run.write(
                f"resize boot disk to {vm.disk_gib} GiB",
                task,
                api,
                image.node,
                path + "/resize",
                "PUT",
                disk="scsi0",
                size=f"{vm.disk_gib}G",
                digest=config["digest"],
            )
            config = verify(api, vm, image, creating=True)
        check(
            boot_disk_mib(config) == vm.disk_gib * 1024, "unexpected cloned disk size"
        )
    nic = (f"virtio={vm.mac}" if vm.mac else "virtio") + f",bridge={vm.bridge}"
    if vm.vlan_id is not None:
        nic += f",tag={vm.vlan_id}"
    data = {
        "digest": config["digest"],
        "description": enrolling(vm, config) if enroll else identity(vm),
        "cores": vm.cores,
        "memory": vm.memory_mib,
        "net0": nic,
        "ipconfig0": f"ip={vm.address},gw={vm.gateway}",
        "nameserver": " ".join(vm.dns),
        "ciuser": "ops",
        "ciupgrade": 0,
        "sshkeys": quote(vm.ssh_key, safe=""),
        "onboot": 1,
    }
    if vm.cpu_model is not None:
        data["cpu"] = vm.cpu_model
    data.update(boot_disk_changes(config, vm.boot_disk, vm.data_disks))
    for index, disk in enumerate(vm.data_disks, 1):
        data[f"scsi{index}"] = new_drive(disk)
    with run.step("infra.cloud-init"):
        # A full clone can take minutes. Check new reservations before attaching its NIC.
        if resume:
            _, present = inspect_target(api, scope, vm)
            check(present, "new VM is no longer visible")
        else:
            wait_for_guest(run, api, scope, vm, "qemu")
        result = run.write(
            "configure network, operator key and first boot",
            api.call,
            "PUT",
            path + "/config",
            data=data,
        )
        check(result is None, "unexpected configuration response")
        configured = verify(api, vm, image)
        check(
            volume(configured, "scsi0") == volume(config, "scsi0")
            and machine_id(configured) == machine_id(config),
            "boot volume or machine changed during configuration",
        )
        if tracks_volumes(vm):
            check_volume_set(api, vm, configured)
    with run.step("infra.first-boot"):
        run.write("first boot", task, api, image.node, path + "/status/start")
        check(
            api.get(path + "/status/current")["status"] == "running", "VM did not start"
        )


def storage_volumes(api, node, vmid, stores):
    result = []
    for name in sorted(stores):
        path = f"/storage/{name}"
        grants = api.get("/access/permissions", path=path).get(path, {})
        check(
            grants.get("Datastore.Allocate") in (0, 1),
            "complete storage visibility required",
        )
        for row in api.get(f"/nodes/{node}/storage/{name}/content", vmid=vmid):
            check(
                row.get("vmid") == vmid
                and not row.get("parent")
                and isinstance(row.get("volid"), str)
                and row["volid"].startswith(name + ":"),
                "unexpected owned volume or parent",
            )
            result.append(row["volid"])
    return sorted(result)


def check_volume_set(api, vm, config):
    """Do not allocate over orphaned volumes or release an occupied slot."""
    expected = []
    if config:
        expected = sorted(
            volume(config, key)
            for key in config
            if re.fullmatch(r"(?:scsi\d+|ide2)", key)
        )
    disk_set = storage_volumes(
        api,
        vm.template.node,
        vm.vmid,
        {vm.storage, *(d.storage for d in vm.data_disks)},
    )
    check(disk_set == expected, "unexpected VM volumes")


def occupied(provider, api, node):
    """Scan live and pending assignments, including unmanaged and offline guests."""
    label(node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
    resources = cluster_resources(api, provider.scope, node)
    rows = [r for r in resources if r["type"] in ("qemu", "lxc")]
    ids = {positive(g["vmid"]) for g in rows}
    names = {g["name"].lower() for g in rows if g.get("name")}
    macs, addresses, volumes = set(), set(), set()
    for guest in rows:
        path = f"/nodes/{quote(node_name(guest['node']), safe='')}/{guest['type']}/{guest['vmid']}"
        for current in (1, 0):
            config = api.get(path + "/config", current=current)
            for key, value in config.items():
                if key in ("name", "hostname"):
                    names.add(value.lower())
                if re.fullmatch(r"(?:net|ipconfig)\d+", key):
                    macs.update(
                        re.findall(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", value.lower())
                    )
                    ip = properties(value).get("ip", "").split("/")[0]
                    if ip and ip not in {"dhcp", "manual"}:
                        addresses.add(ip)
    for resource in resources:
        if resource["type"] == "node":
            check(
                resource["status"] == "online",
                "offline node, cannot verify local volumes",
            )
            for row in disk_inventory(api, quote(node_name(resource["node"]), safe="")):
                volumes.add(row["volid"])
                ids.add(positive(row.get("vmid")))
    return dict(ids=ids, names=names, macs=macs, addresses=addresses, volumes=volumes)


def disk_inventory(api, node):
    for store in api.get(f"/nodes/{node}/storage"):
        if not set(store["content"].split(",")).intersection({"images", "rootdir"}):
            continue
        name = label(store["storage"], "storage")
        path = f"/storage/{name}"
        grants = api.get("/access/permissions", path=path).get(path, {})
        check(
            store.get("active") in (1, "1")
            and grants.get("Datastore.Allocate") in (0, 1),
            "complete storage visibility required for allocation",
        )
        for row in api.get(f"/nodes/{node}/storage/{name}/content"):
            if row.get("content") not in (None, "images", "rootdir"):
                continue
            check(
                isinstance(row.get("volid"), str)
                and row["volid"].startswith(name + ":"),
                "invalid storage listing",
            )
            yield row


def cluster_resources(api, scope, node):
    clusters = [c for c in api.get("/cluster/status") if c["type"] == "cluster"]
    check(len(clusters) == 1 and clusters[0]["name"] == scope, "unexpected PVE cluster")
    check(clusters[0].get("quorate") == 1, "cluster has no quorum")
    rows = api.resources()
    check(
        [r["status"] for r in rows if r["type"] == "node" and r["node"] == node]
        == ["online"],
        "target node is missing or offline",
    )
    return rows


def cluster_guests(api, scope, image):
    rows = cluster_resources(api, scope, image.node)
    return [r for r in rows if r["type"] in ("lxc", "qemu")]


def inspect_target(api, scope, target):
    guests = cluster_guests(api, scope, target.template)
    exists = match(guests, target, target.template.node)
    check_conflicts(api, guests, target)
    return guests, exists


class Guest:
    """Handle bound to one validated allocation and its original cluster."""

    def __init__(self, api, provider, allocation):
        self.api = api
        self.provider = provider
        self.scope = provider.scope
        self.vm = allocation
        self.node = allocation.template.node
        self.path = f"/nodes/{self.node}/qemu/{allocation.vmid}"
        self.volumes = ()

    def identity(self, *, running=False, expected=None):
        config, state = self.observe()
        identity = self.incarnation(config)
        check(not expected or identity == expected, "guest identity changed")
        check(not running or state == "running", "guest is stopped, use host-ctl start")
        return identity

    def prepare(self, run, *, enroll, before_clone):
        api, vm, image = self.api, self.vm, self.vm.template
        root = f"/nodes/{self.node}"
        with run.step("placement.vm"):
            guests, exists = inspect_target(api, self.scope, vm)
            if exists:
                conf = api.get(self.path + "/config", current=1)
                if (
                    conf.get("description", "").strip()
                    != identity(vm) + "-initializing"
                ):
                    verified = verify(api, vm, image)
                    run.emit(f"UNCHANGED {vm.name}")
                    # A lost start request may leave a fully configured, unbound clone.
                    if (
                        vm.mac
                        and not vm.expected_machine_id
                        and not vm.expected_root_volume
                    ):
                        return self.incarnation(verified)
                    return
                # Resume only a verified offline clone with the original marker.
                verify(api, vm, image, creating=True)
        check(
            not vm.external_scsi1
            and not vm.expected_root_volume
            and not vm.expected_machine_id
            and not any(d.volume_id for d in vm.data_disks),
            "external data volumes require an existing VM",
        )
        missing_image = not match(guests, image, self.node)
        before_clone()
        if missing_image:
            from .images import ImageRecipe

            ImageRecipe(self.provider, image, api).create(run)
            with run.step("placement.revalidate"):
                guests, present = inspect_target(api, self.scope, vm)
                check(
                    present == exists and match(guests, image, self.node),
                    "allocation changed during template preparation",
                )
        with run.step("infra.reservations"):
            config = verify(api, image, image)
            check(
                boot_disk_mib(config) <= vm.disk_gib * 1024,
                "cannot shrink template disk",
            )
            needed = vm.disk_gib * 1024
            if exists:
                needed = max(0, needed - boot_disk_mib(conf))
            stores = api.get(root + "/storage")
            totals = {vm.storage: needed * 1024**2}
            for disk in vm.data_disks:
                totals[disk.storage] = (
                    totals.get(disk.storage, 0) + disk.size_gib * 1024**3
                )
            for store, nbytes in totals.items():
                capacity(stores, store, "images", nbytes)
            if tracks_volumes(vm):
                check_volume_set(self.api, self.vm, conf if exists else None)
            networks = api.get(root + "/network", type="any_bridge")
            check(
                any(
                    n["iface"] == vm.bridge
                    and n.get("active") in (1, "1")
                    and (vm.vlan_id is None or n.get("bridge_vlan_aware") in (1, "1"))
                    for n in networks
                ),
                "active bridge or VNet supporting the requested VLAN configuration required",
            )
        clone(run, api, self.scope, vm, root, exists, enroll)
        run.emit(f"CREATED {vm.name}")

    def observe(self, *, missing_ok=False):
        _, exists = inspect_target(self.api, self.scope, self.vm)
        if not exists and missing_ok:
            if tracks_volumes(self.vm):
                check_volume_set(self.api, self.vm, None)
            return None
        check(exists, "allocated guest not found")
        config = verify(self.api, self.vm, self.vm.template)
        if tracks_volumes(self.vm):
            observed = attached_disks(config, self.vm)
            check(
                not self.volumes or self.volumes == observed,
                "guest volume identity changed",
            )
            self.volumes = observed
        state = self.api.get(self.path + "/status/current")
        check(
            state["status"] in ("running", "stopped")
            and state.get("qmpstatus", state["status"]) == state["status"],
            "guest state is not stable",
        )
        return config, state["status"]

    def status(self):
        config, state = self.observe()
        return dict(
            name=self.vm.name,
            vmid=self.vm.vmid,
            node=self.node,
            address=self.vm.address,
            mac=properties(config["net0"])["virtio"].lower(),
            machine_id=machine_id(config),
            state=state,
            volumes=dict(attached_disks(config, self.vm)),
        )

    def incarnation(self, config):
        return f"{self.scope}/{self.node}/{self.vm.vmid}/{machine_id(config)}"

    def current(self, expected):
        config, state = self.observe()
        check(self.incarnation(config) == expected, "guest identity changed")
        return config, state

    def initial_admission(self, expected, routes):
        config, _ = self.current(expected)
        return self.pending_admission(config)

    def pending_admission(self, config):
        return config["description"].strip() == enrolling(self.vm, config)

    def finish_admission(self, run, expected):
        config, _ = self.current(expected)
        if not self.pending_admission(config):
            return
        result = run.write(
            "close initial service admission",
            self.api.call,
            "PUT",
            self.path + "/config",
            data={"digest": config["digest"], "description": identity(self.vm)},
        )
        check(
            result is None and not self.pending_admission(self.current(expected)[0]),
            "initial admission update was not confirmed",
        )

    def start(self, run, require_detached):
        config, state = self.observe()
        if state == "stopped":
            require_detached()
            self.power(run, True, self.incarnation(config))

    def power(self, run, start, expected):
        wanted = "running" if start else "stopped"
        if self.current(expected)[1] == wanted:
            run.emit(f"UNCHANGED {wanted}")
            return
        action = "start" if start else "shutdown"
        options = {} if start else {"timeout": 180, "forceStop": 0}
        run.write(
            action,
            task,
            self.api,
            self.node,
            self.path + "/status/" + action,
            **options,
        )
        check(
            self.current(expected)[1] == wanted,
            "unexpected guest power state after task",
        )

    def deletion_id(self, *, stopped=True, missing_ok=False):
        observed = self.observe(missing_ok=missing_ok)
        if observed is None:
            return None
        config, state = observed
        check(not stopped or state == "stopped", "shutdown required before deletion")
        check(
            not config.get("protection")
            and not self.vm.external_scsi1
            and all(not d.retain and d.volume_id for d in self.vm.data_disks)
            and not any(
                re.fullmatch(r"(?:unused|efidisk|tpmstate)\d+", key) for key in config
            ),
            "protected VM or extra volumes require manual review",
        )
        check(
            [r["name"] for r in self.api.get(self.path + "/snapshot")] == ["current"],
            "VM snapshots require inspection",
        )
        if tracks_volumes(self.vm):
            check_volume_set(self.api, self.vm, config)
            guests = cluster_guests(self.api, self.scope, self.vm.template)
            check(
                not check_conflicts(
                    self.api, guests, self.vm, dict(self.volumes).values()
                ),
                "VM disk is referenced",
            )
        return self.incarnation(config)

    def delete(self, run, expected):
        check(
            self.deletion_id() == expected,
            "guest was replaced before deletion",
        )
        run.write(
            f"delete {expected}",
            task,
            self.api,
            self.node,
            self.path,
            "DELETE",
            purge=0,
            **{"destroy-unreferenced-disks": 0},
        )
        check(self.observe(missing_ok=True) is None, "guest deletion unconfirmed")
