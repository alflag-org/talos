import base64
import hashlib
import json
from dataclasses import replace
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from talos import (
    VM,
    BootDisk,
    ConfigurationError,
    Container,
    ContainerTemplate,
    Host,
    ProxmoxProvider,
    Recipe,
    RegisteredContainer,
    Route,
    Template,
    VerifiedHost,
    allocation,
    cli,
    guests,
    image_name,
    lifecycle,
    running_uuid,
)
from talos.errors import OperationError
from talos.images import import_id

KEY = (
    "ssh-ed25519 "
    + base64.b64encode(
        b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32
    ).decode()
)


UUID = "a7eca24d-bae0-43d7-ace1-612907371697"
INCARNATION = "demo/node1/110/" + UUID


class Cluster:
    def __init__(self):
        self.containers = ()
        self.container_images = ()
        self.allocation_steps = []
        self.binding = "bound"
        self.archives = []
        self.images = {
            "fc45": dict(
                node="node1",
                storage="fast",
                import_storage="local",
                vmid=9000,
                release=45,
                build="1.4",
                sha256="a" * 64,
            )
        }
        self.vms = {
            "worker": dict(
                vmid=110,
                cores=2,
                memory_mib=2048,
                disk_gib=16,
                bridge="vnet1",
                address="192.0.2.10/24",
                gateway="192.0.2.1",
                dns=("192.0.2.2",),
                ssh_key=KEY,
            )
        }
        self.policy = {"routes": {}}
        self.rows = [
            {"type": "node", "node": "node1", "status": "online", "private": "hidden"}
        ]
        self.configs = {}
        self.writes = []
        self.pending = []
        self.quorate = 1
        self.exitstatus = "OK"
        self.running = False
        self.imports = []
        self.volumes = []
        self.snapshots = [{"name": "current", "digest": "first", "running": 0}]
        self.storage_access = {"Datastore.Allocate": 0}
        self.template_access = {"VM.Allocate": 0}
        self.requests = []
        self.secrets = []
        self.available = 100 * 1024**3
        self.vlan_aware = False

    def allocate_container(self, step, ct):
        self.allocation_steps.append(step)
        if step == "begin-delete":
            self.binding = "deleting"
        if step == "release":
            assert not self.volumes
            self.binding = "released"
        return self.binding

    def handler(self, req):
        self.requests.append(req)
        assert req.extensions["sni_hostname"] == "pve.example.org"
        assert req.headers["Authorization"] == "PVEAPIToken=token-id=token-secret"
        path = req.url.path.removeprefix("/api2/json")
        if req.method == "GET":
            data = self.read(path, req.url.params)
        else:
            if path.endswith("/upload"):
                headers = (
                    "Content-Type: " + req.headers["content-type"] + "\r\n\r\n"
                ).encode()
                parts = BytesParser().parsebytes(headers + req.content).get_payload()
                form = {
                    part.get_param(
                        "name", header="content-disposition"
                    ): part.get_payload()
                    for part in parts
                }
                assert form["filename"] == "rootfs"
                if self.container_images:
                    self.archives.append(
                        dict(
                            volid="local:vztmpl/"
                            + next(p.get_filename() for p in parts if p.get_filename()),
                            size=6,
                            ctime=4567,
                        )
                    )
            else:
                form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            if req.method == "DELETE":
                form = dict(req.url.params)
            self.writes.append((req.method, path, form))
            data = self.write(path, form)
        return httpx.Response(200, json={"data": data})

    def read(self, path, params):
        if path == "/access/permissions":
            if params["path"].startswith("/storage/"):
                return {params["path"]: self.storage_access}
            if params["path"].startswith("/vms/"):
                return {params["path"]: self.template_access}
            assert params["path"] == "/"
            return {"/": {"Sys.Audit": 1, "VM.Audit": 1}}
        if path == "/cluster/status":
            return [{"type": "cluster", "name": "demo", "quorate": self.quorate}]
        if path == "/cluster/resources":
            return self.rows
        if path.endswith("/storage"):
            return [
                {
                    "storage": "fast",
                    "active": 1,
                    "content": "images,rootdir",
                    "avail": self.available,
                },
                {
                    "storage": "local",
                    "active": 1,
                    "content": "import,vztmpl",
                    "avail": self.available,
                },
            ]
        if path.endswith("/content"):
            if "vmid" in params:
                return [r for r in self.volumes if r["vmid"] == int(params["vmid"])]
            if params["content"] == "vztmpl":
                return self.archives
            return self.imports if params["content"] == "import" else self.volumes
        if path.endswith("/snapshot"):
            return self.snapshots
        if path.endswith("/network"):
            return [
                {
                    "iface": "vnet1",
                    "active": "1",
                    "bridge_vlan_aware": int(self.vlan_aware),
                }
            ]
        if path.endswith("/pending"):
            return self.pending
        if path.endswith("/config"):
            return self.configs[int(path.split("/")[-2])]
        if path.endswith("/status/current"):
            return {
                "status": "running" if self.running and "/110/" in path else "stopped"
            }
        if "/tasks/UPID:node1:" in path:
            return {"status": "stopped", "exitstatus": self.exitstatus}
        raise AssertionError(path)

    def write(self, path, data):
        if path.endswith("/upload"):
            return "UPID:node1:upload:"
        if path.endswith("/lxc"):
            vmid = int(data["vmid"])
            self.rows.append(
                dict(type="lxc", node="node1", vmid=vmid, name=data["hostname"])
            )
            self.configs[vmid] = dict(
                data,
                cores=int(data["cores"]),
                memory=int(data["memory"]),
                unprivileged=int(data["unprivileged"]),
                digest="container-digest",
                rootfs=f"fast:vm-{vmid}-disk-0,size=16G",
                net0=data["net0"]
                if "hwaddr=" in data["net0"]
                else data["net0"] + ",hwaddr=AA:BB:CC:DD:EE:FF",
            )
            self.volumes.append(dict(vmid=vmid, volid=f"fast:vm-{vmid}-disk-0"))
        elif path.endswith("/download-url"):
            self.imports.append(
                {
                    "volid": "local:import/" + data["filename"],
                    "ctime": 1234,
                    "size": 57200,
                }
            )
        elif "/storage/local/content/" in path:
            volid = path.split("/content/")[1]
            self.archives = [r for r in self.archives if r["volid"] != volid]
            self.imports = [r for r in self.imports if r["volid"] != volid]
        elif path.endswith("/qemu") or path.endswith("/clone"):
            vmid = int(data.get("vmid", data.get("newid")))
            self.rows.append(
                {"node": "node1", "vmid": vmid, "type": "qemu", "name": data["name"]}
            )
            self.configs[vmid] = {
                **(self.configs.get(9000, {})),
                **data,
                "template": 0,
                "smbios1": "uuid=" + UUID,
                "digest": "first",
                "scsi0": "fast:disk,size=5G",
                "ide2": f"fast:vm-{vmid}-cloudinit,media=cdrom",
            }
        elif path.endswith("/template"):
            vmid = int(path.split("/")[-2])
            self.configs[vmid].update(
                template=1, scsi0=f"fast:{vmid}/base-{vmid}-disk-0.qcow2,size=5G"
            )
            for key in ("scsi0", "ide2"):
                self.volumes.append(
                    {"vmid": vmid, "volid": self.configs[vmid][key].split(",")[0]}
                )
        elif path.endswith("/resize"):
            assert data["digest"] == "first"
            self.configs[110].update(
                digest="resized", scsi0="fast:disk,size=" + data["size"]
            )
        elif path.endswith("/config"):
            conf = self.configs[110]
            assert data["digest"] == conf["digest"]
            if set(data) == {"description", "digest"}:
                conf["description"] = data["description"]
                conf["digest"] = "enrolled"
                return None
            conf.update(data)
            for key in ("cores", "onboot", "ciupgrade"):
                conf[key] = int(data[key])
            conf["net0"] = data["net0"].replace("virtio,", "virtio=AA:BB:CC:DD:EE:FF,")
            return None
        elif path.endswith("/status/shutdown"):
            assert data["forceStop"] == "0"
            self.running = False
        elif ("/qemu/" in path or "/lxc/" in path) and path.split("/")[-1].isdigit():
            vmid = int(path.split("/")[-1])
            assert not self.running or vmid != 110
            assert data == {"purge": "0", "destroy-unreferenced-disks": "0"}
            self.rows = [r for r in self.rows if r.get("vmid") != vmid]
            self.volumes = [r for r in self.volumes if r["vmid"] != vmid]
            del self.configs[vmid]
        elif path.endswith("/status/start"):
            self.running = True
        else:
            raise AssertionError(path)
        return "UPID:node1:task:token-id:"


@pytest.fixture
def pve(environment, monkeypatch):
    cluster = Cluster()

    class Site(Recipe):
        def configure(self, host):
            cluster.delegated.append(("configure", host))

    cluster.recipe = Site
    cluster.scope = "demo"
    cluster.extra = []

    def providers():
        images = tuple(Template(name, **spec) for name, spec in cluster.images.items())
        hosts = tuple(
            Host(
                VM(name=name, template=images[0], **spec),
                cluster.recipe(**cluster.policy),
            )
            for name, spec in cluster.vms.items()
        )
        return [
            ProxmoxProvider(
                alias="proxmox",
                url="https://pve.example.internal:8006",
                tls_server_name="pve.example.org",
                cluster=cluster.scope,
                templates=images,
                hosts=hosts,
                containers=cluster.containers,
                container_images=cluster.container_images,
                container_allocation=cluster.allocate_container,
            ),
            *cluster.extra,
        ]

    environment.providers = providers

    def resolve(names):
        assert names == cli.token_names(names[0].split(".")[0])
        cluster.secrets.append(names)
        return dict(zip(names, ("token-id", "token-secret"), strict=True))

    def run(command, *args):
        if command == "image-ctl":
            return cli.image_cli(
                environment.build, lock=environment.path, argv=list(args)
            )
        return cli.host_cli(
            environment.build, lock=environment.path, argv=[command, *args]
        )

    cluster.delegated = []

    def delegate(atlas, name, *args, **kwargs):
        cluster.delegated.append((name, *args))

    monkeypatch.setattr(lifecycle, "invoke", delegate)

    environment.provider.get_many = resolve
    environment.handler = cluster.handler
    cluster.run = run
    return cluster


def test_image_status_uses_provider_token_without_writes(pve, capsys):
    assert pve.run("image-ctl", "status") == 0
    assert "hidden" not in capsys.readouterr().out
    assert not pve.writes
    assert pve.secrets == [["proxmox.api_token_id", "proxmox.api_token_secret"]]


def test_site_receives_verified_machine_and_manual_audit_uses_provider_token(
    pve, environment
):
    assert pve.run("create", "worker") == 0
    assert pve.delegated == [
        ("configure", VerifiedHost("worker", "192.0.2.10", UUID, "demo/node1/110"))
    ]
    assert running_uuid(environment.build(), "worker") == UUID
    assert pve.secrets[-1] == cli.token_names("proxmox")
    pve.running = False
    with pytest.raises(OperationError):
        running_uuid(environment.build(), "worker")


def test_explicit_cpu_model_must_match_before_reusing_a_guest(pve):
    pve.vms["worker"]["cpu_model"] = "x86-64-v3"
    assert pve.run("create", "worker") == 0
    assert pve.configs[110]["cpu"] == "x86-64-v3"
    writes = list(pve.writes)
    pve.configs[110]["cpu"] = "kvm64"
    assert pve.run("create", "worker") == 1
    assert pve.writes == writes


def test_boot_disk_policy_applies_only_to_the_clone_and_blocks_drift(pve):
    pve.vms["worker"]["boot_disk"] = BootDisk(discard=True, ssd=True, iothread=True)
    assert pve.run("create", "worker") == 0
    vm = pve.configs[110]
    assert vm["scsihw"] == "virtio-scsi-single"
    assert vm["scsi0"] == "fast:disk,size=16G,discard=on,ssd=1,iothread=1"
    assert pve.configs[9000]["scsihw"] == "virtio-scsi-pci"
    assert "discard=" not in pve.configs[9000]["scsi0"]
    writes = list(pve.writes)
    assert pve.run("create", "worker") == 0
    vm["scsi0"] = vm["scsi0"].replace("discard=on", "discard=ignore")
    assert pve.run("create", "worker") == 1
    assert pve.writes == writes


def test_disk_tuning_preserves_existing_identity_and_unmanaged_options(pve):
    assert pve.run("create", "worker") == 0
    config = pve.configs[110]
    config["scsi0"] += ",cache=none,serial=keep,ssd=1"
    disk = BootDisk(discard=True)
    pve.vms["worker"]["boot_disk"] = disk
    writes = list(pve.writes)
    assert pve.run("create", "worker") == 1
    changes = guests.boot_disk_changes(config, disk)
    assert changes == {"scsi0": "fast:disk,size=16G,cache=none,serial=keep,discard=on"}
    config.update(changes)
    assert pve.run("create", "worker") == 0
    assert pve.writes == writes


def test_tag_requires_vlan_aware_bridge_and_must_match_on_repeat(pve):
    pve.vms["worker"]["vlan_id"] = 120
    assert pve.run("create", "worker") == 1
    assert 110 not in pve.configs
    pve.vlan_aware = True
    assert pve.run("create", "worker") == 0
    config = pve.configs[110]
    assert "tag=120" in config["net0"].split(",")
    writes = list(pve.writes)
    assert pve.run("create", "worker") == 0
    config["net0"] = config["net0"].replace("tag=120", "tag=130")
    assert pve.run("create", "worker") == 1
    assert pve.writes == writes


def test_external_disk_is_observed_only_after_explicit_attachment(pve):
    vm = pve.vms["worker"]
    assert pve.run("create", "worker") == 0
    writes = list(pve.writes)
    config = pve.configs[110]
    config["scsi1"] = "fast:vm-110-disk-1,size=100G"
    assert pve.run("create", "worker") == 1
    vm["external_scsi1"] = "fast:vm-110-disk-1"
    assert pve.run("create", "worker") == 0
    pve.policy["allocation"] = "allocation"
    assert pve.run("delete", "worker") == 2
    config["scsi1"] = "fast:vm-110-disk-2,size=100G"
    assert pve.run("create", "worker") == 1
    del config["scsi1"]
    assert pve.run("create", "worker") == 1
    assert pve.writes == writes


def test_external_disk_is_never_created_or_adopted_on_a_new_clone(pve):
    pve.vms["worker"]["external_scsi1"] = "fast:vm-110-disk-1"
    assert pve.run("create", "worker") == 1
    assert not pve.writes


def test_create_and_repeat_without_touching_existing_guests(pve, capsys):
    assert pve.run("image-ctl", "create", "fc45") == 0
    download = pve.writes[0][2]
    assert download["verify-certificates"] == "1"
    assert download["checksum"] == "a" * 64
    assert download["url"].endswith("/Fedora-Cloud-Base-Generic-45-1.4.x86_64.qcow2")
    assert pve.run("create", "worker") == 0
    assert [path.split("/")[-1] for _, path, _ in pve.writes] == [
        "download-url",
        "qemu",
        "template",
        "clone",
        "resize",
        "config",
        "start",
    ]
    assert pve.secrets == [cli.token_names("proxmox")] * 2
    assert pve.writes[-2][2]["sshkeys"].startswith("ssh-ed25519%20")
    assert pve.writes[-2][2]["ciuser"] == "ops"
    assert pve.run("create", "worker") == 0
    assert len(pve.delegated) == 2
    pve.running = False
    assert pve.run("create", "worker") == 1
    assert pve.run("image-ctl", "create", "fc45") == 0
    assert len(pve.writes) == 7
    assert not pve.running
    out = capsys.readouterr().out
    assert "UNCHANGED" in out and "token-" not in out and KEY not in out


@pytest.mark.parametrize(
    "field,value",
    [
        ("vmid", 9000),
        ("cores", True),
        ("cpu_model", "x86-64-v3,flags=+aes"),
        ("disk_gib", -1),
        ("boot_disk", {"discard": "on"}),
        ("external_scsi1", ""),
        ("external_scsi1", "fast:vm-110-disk-1,size=100G"),
        ("address", "192.0.2.0/24"),
        ("gateway", "192.0.3.1"),
        ("ssh_key", KEY + "\n" + KEY),
        ("ssh_key", "private"),
        ("bridge", "br0,tag=10"),
        ("vlan_id", True),
        ("vlan_id", 0),
        ("vlan_id", 4095),
        ("dns", ("invalid",)),
    ],
)
def test_invalid_input_stops_before_secrets_and_io(pve, field, value):
    pve.vms["worker"][field] = value
    assert pve.run("create", "worker") == 2
    assert not pve.secrets and not pve.requests


def test_duplicate_allocation_address(pve):
    pve.vms["worker2"] = {**pve.vms["worker"], "vmid": 111}
    assert pve.run("create", "worker") == 2
    assert not pve.requests


@pytest.mark.parametrize(
    "cause", ["quorum", "node", "capacity", "import", "vmid", "name"]
)
def test_conflict_blocks_template_creation(pve, cause):
    if cause == "quorum":
        pve.quorate = 0
    elif cause == "node":
        pve.rows[0]["status"] = "offline"
    elif cause == "capacity":
        pve.available = 0
    elif cause == "import":
        pve.imports = [
            {
                "volid": import_id(Template("fc45", **pve.images["fc45"])),
                "size": 12,
                "ctime": 10,
            }
        ]
    else:
        pve.rows.append(
            {
                "type": "lxc",
                "node": "node1",
                "vmid": 9000 if cause == "vmid" else 999,
                "name": "fc45" if cause == "name" else "old",
            }
        )
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert not pve.writes


@pytest.mark.parametrize(
    "cause", ["pending", "drift", "ip", "shrink", "network", "injected"]
)
def test_clone_refuses_unsafe_source_or_target(pve, cause):
    assert pve.run("image-ctl", "create", "fc45") == 0
    if cause == "pending":
        pve.pending = [{"key": "name", "pending": "new"}]
    elif cause == "drift":
        pve.configs[9000]["description"] = "unmanaged"
    elif cause == "ip":
        pve.rows.append({"type": "lxc", "node": "node1", "vmid": 111, "name": "old"})
        pve.configs[111] = {"net0": "name=eth0,ip=192.0.2.10/24"}
    elif cause == "shrink":
        pve.configs[9000]["scsi0"] = "fast:disk,size=20G"
    elif cause == "network":
        pve.vms["worker"]["bridge"] = "absent"
    else:
        pve.configs[9000]["cicustom"] = "local:snippets/override"
    assert pve.run("create", "worker") == 1
    assert len(pve.writes) == 3


def test_address_reserved_while_cloning_leaves_an_offline_guest(pve, monkeypatch):
    assert pve.run("image-ctl", "create", "fc45") == 0
    write = pve.write

    def reserve(path, data):
        if path.endswith("/clone"):
            pve.rows.append(
                {"type": "qemu", "node": "node1", "vmid": 222, "name": "other"}
            )
            pve.configs[222] = {"ipconfig0": "ip=192.0.2.10/24"}
        return write(path, data)

    monkeypatch.setattr(pve, "write", reserve)
    assert pve.run("create", "worker") == 1
    assert pve.writes[-1][1].endswith("/resize")
    assert "net0" not in pve.configs[110]
    assert not pve.running


def test_pending_rename_blocks_template_creation(pve, monkeypatch):
    pve.rows.append({"type": "qemu", "node": "node1", "vmid": 111, "name": "old"})
    read = pve.read

    def pending(path, params):
        if path.endswith("/111/config"):
            return {"name": "old" if params["current"] == "1" else "fc45"}
        return read(path, params)

    monkeypatch.setattr(pve, "read", pending)
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert not pve.writes


def test_incomplete_provider_token_stops_before_network(pve, environment):
    environment.provider.get_many = lambda names: {names[0]: "id"}
    assert pve.run("image-ctl", "create", "fc45") == 2
    assert not pve.requests


def test_ambiguous_start_cannot_restart_a_previously_created_guest(pve, monkeypatch):
    assert pve.run("image-ctl", "create", "fc45") == 0
    write = pve.write

    def timeout(path, data):
        if path.endswith("/start"):
            raise httpx.ReadTimeout("token-secret")
        return write(path, data)

    monkeypatch.setattr(pve, "write", timeout)
    assert pve.run("create", "worker") == 1
    assert pve.run("create", "worker") == 1
    assert len(pve.writes) == 7
    assert not pve.running


def test_failed_download_never_retries_or_deletes(pve, capsys):
    pve.exitstatus = "error: token-secret"
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert len(pve.writes) == 1
    assert "token-secret" not in capsys.readouterr().err


def test_unknown_task_outcome_has_a_deadline(monkeypatch):
    times = iter([0, 1801])
    monkeypatch.setattr(guests.time, "monotonic", lambda: next(times))
    api = type("API", (), {"call": lambda *args, **kwargs: "UPID:node1:one:"})
    with pytest.raises(OperationError, match="timed out"):
        guests.task(api, "node1", "/start")


@pytest.mark.parametrize(
    "args",
    [
        ("create", "worker", "--apply"),
        ("create", "worker", "--provider", "other"),
        ("create", "worker", "--config", "other"),
        ("delete", "worker", "--confirm", INCARNATION),
        ("in", "worker", "web"),
        ("out", "worker", "--service", "web"),
        ("retire", "worker"),
        ("rebuild", "worker"),
        ("configure", "worker"),
        ("build", "worker"),
        ("plan", "worker"),
        ("stop",),
        ("image-ctl", "status", "fc45"),
        ("image-ctl", "create", "fc45", "--apply"),
        ("image-ctl", "delete"),
        ("image-ctl", "create", "fc45", "--config", "file"),
    ],
)
def test_rejects_extra_inputs_before_io(pve, args):
    with pytest.raises(SystemExit) as exc:
        pve.run(*args)
    assert exc.value.code == 2
    assert not pve.requests and not pve.secrets


def test_delete_requires_independent_evidence(pve):
    assert pve.run("delete", "worker") == 2
    assert not pve.requests and not pve.secrets


@pytest.fixture
def allocated(pve):
    assert pve.run("image-ctl", "create", "fc45") == 0
    assert pve.run("create", "worker") == 0
    pve.writes.clear()
    return pve


def test_retry_after_interrupted_resize_never_reclones(pve, monkeypatch):
    assert pve.run("image-ctl", "create", "fc45") == 0
    write = pve.write

    def lost(path, data):
        result = write(path, data)
        if path.endswith("/resize"):
            raise httpx.ReadTimeout("reply lost")
        return result

    monkeypatch.setattr(pve, "write", lost)
    assert pve.run("create", "worker") == 1
    assert pve.run("create", "worker") == 0
    assert [p.split("/")[-1] for _, p, _ in pve.writes[3:]] == [
        "clone",
        "resize",
        "config",
        "start",
    ]


def test_shutdown_requires_explicit_membership_and_rechecks_power(allocated):
    pve = allocated
    pve.policy["routes"] = None
    assert pve.run("stop", "worker") == 2
    pve.policy["routes"] = {}
    for name in ("stop", "stop", "start", "start"):
        assert pve.run(name, "worker") == 0
    assert [path.split("/")[-1] for _, path, _ in pve.writes] == ["shutdown", "start"]


def test_create_delegates_verified_host_and_aborts_before_monitoring(
    allocated, monkeypatch
):
    pve = allocated
    pve.policy["monitoring"] = "monitor"
    calls = []

    class Reject(pve.recipe):
        def verify(self, host):
            calls.append(host)
            raise OperationError("failed")

    pve.recipe = Reject
    pve.delegated.clear()
    assert pve.run("create", "worker") == 1
    assert calls == [VerifiedHost("worker", "192.0.2.10", UUID, "demo/node1/110")]
    assert pve.delegated == [("configure", calls[0])]
    pve.running = False
    assert pve.run("create", "worker") == 1
    assert len(calls) == 1 and not pve.writes


def test_all_services_must_be_drained(allocated, monkeypatch):
    from talos.services import AtlasService, State

    pve = allocated
    pve.policy["routes"] = {name: Route("traffic") for name in ("blue", "green")}
    for busy in [State(True, False, True), State(False, False, True)]:
        monkeypatch.setattr(
            AtlasService,
            "state",
            lambda self, busy=busy: (
                busy if self.args[0] == "green" else State(False, True, False)
            ),
        )
        assert pve.run("stop", "worker") == 1
        assert pve.running and not pve.writes


@pytest.fixture
def lifecycle_policy(allocated, monkeypatch):
    pve = allocated
    pve.policy.update(allocation="allocation", monitoring="watch")
    pve.proof = {"state": "bound", "target": INCARNATION, "address": "192.0.2.10"}
    pve.actions = []

    def site(atlas, command, action, target, name, address, *, timeout, capture):
        assert command == "allocation" and name == "worker" and address == "192.0.2.10"
        assert target == (
            "demo/node1/110" if action in ("authorize", "reserve") else INCARNATION
        )
        pve.actions.append(action)
        if action == "begin-delete":
            assert 110 in pve.configs and not pve.running
            pve.proof["state"] = "deleting"
        if action == "release":
            assert 110 not in pve.configs
            pve.proof["state"] = "released"
        if action == "bind":
            pve.proof["state"] = "bound"
        return json.dumps(pve.proof).encode() if capture else None

    monkeypatch.setattr(allocation, "invoke", site)
    return pve


@pytest.mark.parametrize(
    "reason",
    [
        "protected",
        "replaced",
        "extra-volume",
        "wrong-reservation",
        "wrong-address",
        "missing-identity",
        "recycled",
        "wrong-cluster",
        "released",
        "unallocated",
        "legacy-backup",
    ],
)
def test_delete_requires_authorized_current_guest(lifecycle_policy, reason):
    pve = lifecycle_policy
    conf = pve.configs[110]
    if reason == "protected":
        conf["protection"] = 1
    elif reason == "replaced":
        conf["smbios1"] = "uuid=" + UUID[::-1]
    elif reason == "extra-volume":
        conf["unused0"] = "fast:another-disk"
    elif reason == "wrong-address":
        pve.proof["address"] = "192.0.2.88"
    elif reason == "wrong-reservation":
        pve.proof["target"] = INCARNATION.replace("/110/", "/111/")
    elif reason == "wrong-cluster":
        pve.proof["target"] = INCARNATION.replace("demo", "other")
    elif reason == "missing-identity":
        del pve.proof["target"]
    elif reason == "recycled":
        pve.proof["target"] = "demo/node1/110/" + UUID[::-1]
    elif reason == "legacy-backup":
        pve.proof["state"] = "backed-up"
    elif reason == "released":
        pve.proof["state"] = "released"
    else:
        pve.proof.update(state="absent", target=None)
    assert pve.run("delete", "worker") == 1
    assert not pve.writes and pve.running


@pytest.mark.parametrize("reason", ["denied", "unchanged", "replaced", "secret"])
def test_deletion_requires_confirmed_intent_and_stable_guest(
    lifecycle_policy, reason, monkeypatch, capsys
):
    pve = lifecycle_policy
    site = allocation.invoke

    def fail(*args, **kwargs):
        if args[2] == "authorize" and reason == "denied":
            raise OperationError("policy refused")
        if args[2] == "begin-delete":
            if reason == "unchanged":
                return json.dumps(pve.proof)
            elif reason == "replaced":
                pve.configs[110]["smbios1"] = "uuid=" + UUID[::-1]
            elif reason == "secret":
                return b"private-response"
        return site(*args, **kwargs)

    monkeypatch.setattr(allocation, "invoke", fail)
    assert pve.run("delete", "worker") == 1
    assert 110 in pve.configs and "release" not in pve.actions
    assert pve.running == (reason == "denied")
    assert "private-response" not in capsys.readouterr().err


def test_delete_resumes_verified_cleanup_and_recreates_from_same_recipe(
    lifecycle_policy, monkeypatch
):
    pve = lifecycle_policy
    original = lifecycle.invoke
    cleanup = []

    def interrupt(atlas, name, *args, **kwargs):
        if name == "watch" and args[0] == "unregister":
            assert 110 not in pve.configs and args[1] == INCARNATION
            cleanup.append(args[0])
            if len(cleanup) == 1:
                raise OperationError("monitoring unavailable")
        return original(atlas, name, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "invoke", interrupt)
    assert pve.run("delete", "worker") == 1
    assert pve.actions == ["authorize", "begin-delete"]
    assert pve.run("delete", "worker") == 0
    assert pve.actions[2:] == ["authorize", "release"]
    assert pve.run("delete", "worker") == 0
    assert pve.actions[4:] == ["authorize"]
    assert cleanup == ["unregister", "unregister"]
    assert [method for method, _, _ in pve.writes] == ["POST", "DELETE"]
    assert pve.run("create", "worker") == 0
    assert pve.actions[-2:] == ["reserve", "bind"]
    assert pve.running


def test_python_allocation_hook_retries_a_lost_delete_confirmation(pve):
    actions = []
    record = {"state": "absent", "target": None, "address": "192.0.2.10"}

    def allocate(action, target, host, address):
        assert host == "worker" and address == record["address"]
        actions.append(action)
        if action == "reserve":
            assert target == "demo/node1/110" and 110 not in pve.configs
        elif action == "bind":
            assert pve.running and target == INCARNATION
            record.update(state="bound", target=target)
        elif action == "begin-delete":
            assert target == record["target"] and not pve.running
            if record["state"] == "bound":
                record.update(state="deleting")
                raise OperationError("confirmation lost")
        elif action == "release":
            assert 110 not in pve.configs and target == record["target"]
            record.update(state="released")
        return record

    pve.policy["allocation"] = allocate
    assert pve.run("create", "worker") == 0
    assert pve.run("delete", "worker") == 1
    assert 110 in pve.configs and not pve.running
    assert pve.run("delete", "worker") == 0
    assert actions == [
        "reserve",
        "bind",
        "authorize",
        "begin-delete",
        "authorize",
        "begin-delete",
        "release",
    ]


def test_missing_guest_cannot_release_unverified_slot(lifecycle_policy):
    pve = lifecycle_policy
    pve.rows.pop()
    assert pve.run("delete", "worker") == 1
    assert pve.actions == ["authorize"] and not pve.writes


@pytest.fixture
def web(pve, monkeypatch):
    from talos import services

    pve.policy.update(
        on_create="serving",
        monitoring="watch",
        routes={name: Route("traffic") for name in ("api", "web")},
    )
    pve.active = set()
    pve.unhealthy = set()
    pve.transitions = []

    def route(atlas, command, action, service, target, address, **kwargs):
        assert command == "traffic" and target == "demo/node1/110"
        if action == "status":
            return json.dumps(
                {
                    "service": service,
                    "target": target,
                    "active": service in pve.active,
                    "drained": service not in pve.active,
                    "healthy": service not in pve.unhealthy,
                }
            )
        assert pve.running
        assert ("watch", "verify", INCARNATION, "worker", address) in pve.delegated
        pve.transitions.append((action, service))
        if action == "admit":
            pve.active.add(service)
        else:
            pve.active.remove(service)

    monkeypatch.setattr(services, "invoke", route)
    return pve


def test_create_prepares_image_and_preserves_intentional_out(web):
    assert web.run("create", "worker") == 0
    assert web.secrets == [["proxmox.api_token_id", "proxmox.api_token_secret"]]
    assert web.delegated[0] == (
        "configure",
        VerifiedHost("worker", "192.0.2.10", UUID, "demo/node1/110"),
    )
    assert web.active == {"api", "web"}
    assert web.run("create", "worker") == 0
    assert web.run("stop", "worker") == 1
    assert web.run("out", "worker") == 0
    assert web.run("out", "worker") == 0
    assert web.run("create", "worker") == 0
    assert not web.active
    assert web.run("stop", "worker") == 0
    assert web.run("start", "worker") == 0
    assert not web.active
    assert web.run("in", "worker") == 0
    assert web.run("in", "worker") == 0
    assert web.transitions == [
        (action, name)
        for action in ("admit", "withdraw", "admit")
        for name in ("api", "web")
    ]
    assert sum(p.endswith("/clone") for _, p, _ in web.writes) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_failed_first_admission_resumes_unless_cancelled(web, cancel):
    web.unhealthy.add("web")
    assert web.run("create", "worker") == 1
    assert web.running and not web.transitions
    if cancel:
        assert web.run("out", "worker") == 0
    web.unhealthy.clear()
    assert web.run("create", "worker") == 0
    assert web.active == (set() if cancel else {"api", "web"})


def test_delete_drains_every_member_before_shutdown(web, lifecycle_policy, monkeypatch):
    pve = lifecycle_policy
    assert web.active == {"api", "web"}
    write = pve.write

    def checked_write(path, data):
        assert not pve.active
        return write(path, data)

    monkeypatch.setattr(pve, "write", checked_write)
    assert pve.run("delete", "worker") == 0
    assert pve.transitions[-2:] == [("withdraw", "api"), ("withdraw", "web")]
    assert pve.actions == ["authorize", "begin-delete", "release"]


def test_monitoring_failure_blocks_all_admissions(web, monkeypatch):
    def fail(atlas, command, *args, **kwargs):
        if command == "watch" and args[0] == "verify":
            raise OperationError("not monitored")

    monkeypatch.setattr(lifecycle, "invoke", fail)
    assert web.run("create", "worker") == 1
    assert web.run("in", "worker") == 1
    assert not web.transitions


def test_preexisting_active_route_blocks_creation(web):
    web.active.add("web")
    assert web.run("create", "worker") == 1
    assert not web.writes and not web.delegated


def test_preflight_reports_missing_commands_before_mutation(pve, monkeypatch, capsys):
    from subprocess import CompletedProcess

    from talos import services, targets

    ops = pve.policy
    ops.update(
        on_create="serving",
        monitoring="observer",
        allocation="allocation",
        routes={"web": Route("web-routing")},
    )

    def catalog(argv, **kwargs):
        assert argv[1:] == ["command", "list"]
        return CompletedProcess(argv, 0, stdout=b"provision\nweb-routing\n")

    monkeypatch.setattr(services.subprocess, "run", catalog)
    monkeypatch.setattr(targets, "require_commands", services.require_commands)
    assert pve.run("create", "worker") == 2
    assert "allocation, observer" in capsys.readouterr().err
    assert not pve.secrets and not pve.requests


def test_standby_recipe_never_admits_without_explicit_in(web):
    web.policy["on_create"] = "standby"
    assert web.run("create", "worker") == 0
    assert web.running and not web.transitions
    assert web.run("in", "worker") == 0
    assert web.active == {"api", "web"}


def test_drift_during_admission_does_not_complete_first_build(web, monkeypatch):
    from talos import services

    invoke = services.invoke

    def lose_member(*args, **kwargs):
        result = invoke(*args, **kwargs)
        if args[2:4] == ("admit", "web"):
            web.active.remove("api")
        return result

    monkeypatch.setattr(services, "invoke", lose_member)
    assert web.run("create", "worker") == 1
    assert web.active == {"web"}
    assert web.run("create", "worker") == 0
    assert web.active == {"api", "web"}
    assert web.transitions == [("admit", "api"), ("admit", "web"), ("admit", "api")]


def test_wrong_incarnation_cannot_reuse_pending_admission(web):
    web.unhealthy.add("web")
    assert web.run("create", "worker") == 1
    web.configs[110]["smbios1"] = "uuid=" + UUID[::-1]
    web.unhealthy.clear()
    assert web.run("create", "worker") == 1
    assert not web.transitions


def test_generations_coexist_and_only_unused_placement_is_removed(pve, capsys):
    assert pve.run("image-ctl", "create", "fc45") == 0
    pve.images["new"] = {
        **pve.images["fc45"],
        "vmid": 9001,
        "build": "1.5",
        "sha256": "b" * 64,
    }
    assert pve.run("image-ctl", "create", "new") == 0
    assert len(pve.imports) == 2
    capsys.readouterr()
    assert pve.run("image-ctl", "status") == 0
    old, new = json.loads(capsys.readouterr().out)
    assert old["hosts"] == ["worker"] and not new["hosts"]
    assert old["state"] == new["state"] == "ready"
    assert new["build"] == "1.5" and new["sha256"] == "b" * 64
    pve.writes.clear()
    pve.secrets.clear()
    assert pve.run("image-ctl", "delete", "fc45") == 1
    assert not pve.writes and not pve.secrets
    assert pve.run("image-ctl", "delete", "new") == 0
    assert pve.secrets[0] == cli.token_names("proxmox")
    assert pve.run("image-ctl", "delete", "new") == 0
    assert [w[0] for w in pve.writes] == ["DELETE", "DELETE"]
    assert set(pve.configs) == {9000} and len(pve.imports) == 1
    assert pve.run("image-ctl", "create", "fc45") == 0
    assert len(pve.writes) == 2


@pytest.fixture
def unused(pve):
    pve.vms.clear()
    assert pve.run("image-ctl", "create", "fc45") == 0
    pve.writes.clear()
    return pve


@pytest.mark.parametrize(
    "problem",
    [
        "marker",
        "template",
        "snapshot",
        "extra",
        "pending",
        "lock",
        "protected",
        "ctime",
        "size",
        "linked",
        "orphan",
        "disk",
        "hidden",
        "no-delete",
        "running",
    ],
)
def test_delete_refuses_conflicts_and_uncertain_ownership(unused, problem):
    config = unused.configs[9000]
    if problem == "marker":
        config["description"] = "foreign"
    elif problem == "template":
        config["template"] = 0
    elif problem == "snapshot":
        unused.snapshots.append({"name": "saved"})
    elif problem == "extra":
        config["unused0"] = "fast:vm-9000-disk-2"
    elif problem == "pending":
        unused.pending.append({"key": "net0", "pending": "virtio"})
    elif problem == "lock":
        config["lock"] = "backup"
    elif problem == "protected":
        config["protection"] = 1
    elif problem in ("ctime", "size"):
        unused.imports[0][problem] += 1
    elif problem == "linked":
        unused.volumes.append(
            {
                "vmid": 123,
                "volid": "fast:vm-123-disk-0",
                "parent": "../9000/base-9000-disk-0.qcow2",
            }
        )
    elif problem == "orphan":
        unused.rows.pop()
        unused.volumes.clear()
    elif problem == "disk":
        unused.volumes.pop()
    elif problem == "hidden":
        unused.storage_access = {}
    elif problem == "no-delete":
        unused.template_access = {}
    elif problem == "running":
        unused.snapshots[0]["running"] = 1
    assert unused.run("image-ctl", "delete", "fc45") == (
        2 if problem in ("hidden", "no-delete") else 1
    )
    assert not unused.writes


def test_limited_audit_reports_incomplete_disk_visibility(unused, capsys):
    capsys.readouterr()
    unused.storage_access = {}
    assert unused.run("image-ctl", "status") == 0
    (result,) = json.loads(capsys.readouterr().out)
    assert result["linked_volumes"] is None
    assert not unused.writes


@pytest.mark.parametrize("current", ["0", "1"])
def test_external_consumer_blocks_delete_even_without_inventory(
    unused, monkeypatch, current, capsys
):
    unused.rows.append({"type": "qemu", "node": "node1", "name": "peer", "vmid": 112})
    read = unused.read

    def consumer(path, params):
        if path.endswith("/112/config"):
            return (
                {"scsi1": unused.configs[9000]["scsi0"]}
                if params["current"] == current
                else {}
            )
        return read(path, params)

    monkeypatch.setattr(unused, "read", consumer)
    capsys.readouterr()
    assert unused.run("image-ctl", "status") == 0
    assert json.loads(capsys.readouterr().out)[0]["references"] == ["qemu:112"]
    assert unused.run("image-ctl", "delete", "fc45") == 1
    assert not unused.writes


def test_delete_rechecks_template_after_import_cleanup_and_converges(
    unused, monkeypatch
):
    write = unused.write

    def changed(path, form):
        result = write(path, form)
        unused.configs[9000]["digest"] = "changed"
        unused.snapshots[0]["digest"] = "changed"
        return result

    monkeypatch.setattr(unused, "write", changed)
    assert unused.run("image-ctl", "delete", "fc45") == 1
    assert not unused.imports and 9000 in unused.configs
    monkeypatch.setattr(unused, "write", write)
    assert unused.run("image-ctl", "delete", "fc45") == 0
    assert not unused.configs and len(unused.writes) == 2


def test_image_generation_must_agree_before_any_api_operation(pve, environment):
    other = {**pve.images["fc45"], "build": "1.5"}
    pve.extra.append(
        ProxmoxProvider(
            alias="second",
            url="https://other.example",
            cluster="other",
            templates=(Template("fc45", **other),),
        )
    )
    assert pve.run("image-ctl", "create", "fc45") == 2
    assert not pve.secrets and not pve.requests


def test_no_images_is_a_valid_read_only_configuration(pve, capsys):
    pve.images.clear()
    pve.vms.clear()
    assert pve.run("image-ctl", "status") == 0
    assert json.loads(capsys.readouterr().out) == []
    assert pve.run("image-ctl", "create", "missing") == 2
    assert not pve.secrets and not pve.requests


@pytest.fixture
def west(pve, environment):
    other = Cluster()
    pve.extra.append(
        ProxmoxProvider(
            alias="west",
            tls_server_name="pve.example.org",
            url="https://west.example",
            cluster="west-cluster",
            templates=(Template("fc45", **other.images["fc45"]),),
        )
    )

    def route(request):
        if request.url.host != "west.example":
            return pve.handler(request)
        if request.url.path.endswith("/cluster/status"):
            return httpx.Response(
                200,
                json={
                    "data": [{"type": "cluster", "name": "west-cluster", "quorate": 1}]
                },
            )
        return other.handler(request)

    environment.handler = route
    return other


def test_same_vmid_is_bound_only_to_the_selected_cluster(pve, west, environment):
    from dataclasses import replace

    provider = pve.extra[0]
    spec = dict(pve.vms["worker"], address="192.0.2.11/24")
    vm = VM(name="worker-west", template=provider.templates[0], **spec)
    pve.extra[0] = replace(provider, hosts=(Host(vm, pve.recipe(**pve.policy)),))
    assert pve.run("create", vm.name) == 0
    assert pve.delegated == [
        (
            "configure",
            VerifiedHost(vm.name, "192.0.2.11", UUID, "west-cluster/node1/110"),
        )
    ]
    assert running_uuid(environment.build(), vm.name) == UUID
    assert pve.run("stop", vm.name) == 0
    assert not west.running and west.writes
    assert not pve.requests
    assert pve.secrets == [cli.token_names("west")] * 3


def test_image_placements_preflight_together_and_protect_all_references(pve, west):
    pve.vms.clear()
    other = west
    other.available = 0
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert not pve.writes and not other.writes
    assert pve.secrets == [cli.token_names("proxmox"), cli.token_names("west")]
    other.available = pve.available
    assert pve.run("image-ctl", "create", "fc45") == 0
    assert len(pve.writes) == len(other.writes) == 3
    other.configs[9000]["protection"] = 1
    assert pve.run("image-ctl", "delete", "fc45") == 1
    assert len(pve.writes) == len(other.writes) == 3
    del other.configs[9000]["protection"]
    assert pve.run("image-ctl", "delete", "fc45") == 0
    assert not pve.configs and not other.configs


def test_orphaned_import_is_visible_and_never_adopted(pve, capsys):
    pve.vms.clear()
    pve.exitstatus = "failure"
    assert pve.run("image-ctl", "create", "fc45") == 1
    capsys.readouterr()
    assert pve.run("image-ctl", "status") == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "orphan"
    assert pve.run("image-ctl", "delete", "fc45") == 1
    assert len(pve.writes) == 1


def test_image_drift_is_reported_without_replacing_the_old_generation(unused, capsys):
    unused.images["fc45"]["build"] = "1.6"
    capsys.readouterr()
    assert unused.run("image-ctl", "status") == 1
    assert json.loads(capsys.readouterr().out)[0]["state"] == "conflict"
    for verb in ("create", "delete"):
        assert unused.run("image-ctl", verb, "fc45") == 1
    assert not unused.writes


@pytest.mark.parametrize(
    "verb", [("create", "worker"), ("image-ctl", "delete", "fc45")]
)
def test_host_and_image_changes_share_one_lock(pve, environment, verb):
    environment.path.touch()
    with cli.exclusive(environment.path, True):
        assert pve.run(*verb) == 1
    assert not pve.secrets and not pve.requests


@pytest.mark.parametrize("status", [401, 403, 302, 500])
def test_provider_errors_stop_before_mutation_and_hide_response(
    pve, environment, status, capsys
):
    def fail(request):
        return httpx.Response(
            status, text="token-secret", headers={"Location": "https://other.example"}
        )

    environment.handler = fail
    assert pve.run("create", "worker") == (1 if status == 500 else 2)
    assert [request.method for request in environment.requests] == ["GET"]
    out = capsys.readouterr()
    assert "token-secret" not in out.out + out.err


def test_secret_resolution_failure_stops_before_network(pve, environment, capsys):
    def fail(names):
        raise RuntimeError("token-secret")

    environment.provider.get_many = fail
    assert pve.run("image-ctl", "create", "fc45") == 2
    assert not environment.requests
    assert "token-secret" not in capsys.readouterr().err


def test_incomplete_audit_visibility_cannot_authorize_writes(pve, monkeypatch):
    read = pve.read

    def restricted(path, params):
        if path == "/access/permissions" and params["path"] == "/":
            return {"/": {"Sys.Audit": 1}}
        return read(path, params)

    monkeypatch.setattr(pve, "read", restricted)
    assert pve.run("image-ctl", "create", "fc45") == 2
    assert not pve.writes


def test_wrong_cluster_stops_host_and_image_actions(pve, environment):
    pve.scope = "another"
    assert pve.run("create", "worker") == 1
    assert pve.run("image-ctl", "create", "fc45") == 1
    assert not pve.writes


@pytest.mark.parametrize(
    "url", ["http://host", "https://user:secret@example.org", "https://host:0"]
)
def test_invalid_configuration_stops_before_network(pve, environment, url, capsys):
    pve.extra.append(ProxmoxProvider(alias="other", cluster="other", url=url))
    assert pve.run("image-ctl", "status") == 2
    assert not environment.requests and not pve.secrets
    assert "secret" not in capsys.readouterr().err


@pytest.fixture
def staging(pve, tmp_path):
    archive = tmp_path / "rootfs.tar.gz"
    archive.write_bytes(b"rootfs")
    pve.vlan_aware = True
    pve.containers = (
        Container(
            **pve.vms.pop("worker"),
            name="resolver-next",
            node="node1",
            storage="fast",
            template_storage="local",
            archive=str(archive),
            sha256=hashlib.sha256(b"rootfs").hexdigest(),
            vlan_id=120,
        ),
    )
    return pve


def test_stage_container_once_without_enrollment(staging):
    assert staging.run("stage", "resolver-next") == 0
    upload, create, start = staging.writes
    assert upload[2]["checksum"] == staging.containers[0].sha256
    assert create[2]["unprivileged"] == "1"
    assert create[2]["features"] == "nesting=1"
    assert create[2]["onboot"] == create[2]["start"] == "0"
    assert create[2]["ssh-public-keys"] == KEY
    assert start[1].endswith("/lxc/110/status/start")
    assert staging.run("stage", "resolver-next") == 1
    assert staging.run("delete", "resolver-next") == 2
    assert len(staging.writes) == 3
    assert not staging.delegated


def test_stage_checks_address_before_downloading(staging):
    staging.rows.append(dict(type="qemu", node="node1", name="other", vmid=101))
    staging.configs[101] = {"ipconfig0": "ip=" + staging.containers[0].address}
    assert staging.run("stage", "resolver-next") == 1
    assert not staging.writes


def test_unexpected_privileged_container_stays_offline(staging, monkeypatch):
    write = staging.write

    def change(path, data):
        result = write(path, data)
        if path.endswith("/lxc"):
            staging.configs[110]["unprivileged"] = 0
        return result

    monkeypatch.setattr(staging, "write", change)
    assert staging.run("stage", "resolver-next") == 1
    assert len(staging.writes) == 2
    assert not staging.running


def test_modified_rootfs_never_uploaded(staging):
    Path(staging.containers[0].archive).write_bytes(b"changed")
    assert staging.run("stage", "resolver-next") == 1
    assert not staging.writes


def test_create_and_explicit_admission_verify_once_per_host(web):
    class Site(web.recipe):
        def verify(self, host):
            web.delegated.append(("verify", host))

    web.recipe = Site
    assert web.run("create", "worker") == 0
    assert web.active == {"api", "web"}
    assert web.run("out", "worker") == 0
    assert not web.active
    assert web.run("in", "worker") == 0
    assert web.active == {"api", "web"}
    target = VerifiedHost("worker", "192.0.2.10", UUID, "demo/node1/110")
    assert web.delegated == [
        ("configure", target),
        ("verify", target),
        ("watch", "register", INCARNATION, target.name, target.address),
        ("watch", "verify", INCARNATION, target.name, target.address),
        ("verify", target),
        ("watch", "verify", INCARNATION, target.name, target.address),
    ]


@pytest.fixture
def shared(staging, tmp_path):
    image = ContainerTemplate(
        node="node1",
        storage="local",
        release=45,
        generation="20261225211203",
        build="20261224_20:33",
        sha256="a" * 64,
        recipe_sha256="b" * 64,
        state_dir=tmp_path / "images",
        prepare=lambda image, path: path.write_bytes(b"rootfs"),
    )
    staging.container_images = (image,)
    staging.containers = (
        replace(
            staging.containers[0],
            name="resolver",
            image=image.name,
            mac="02:11:22:33:44:55",
            archive=None,
            sha256=None,
        ),
    )
    return staging


def test_shared_template_and_new_container(shared):
    name = shared.container_images[0].name
    assert name == "fedora-45-lxc-amd64-20261225211203"
    assert shared.run("create", "resolver") == 1
    assert not shared.allocation_steps
    assert shared.run("image-ctl", "create", name) == 0
    assert shared.run("image-ctl", "create", name) == 0
    assert shared.run("image-ctl", "status") == 0
    assert shared.run("image-ctl", "delete", name) == 1
    assert shared.run("create", "resolver") == 0
    assert shared.run("create", "resolver") == 0
    assert shared.allocation_steps == ["reserve", "bind", "resume", "bind"]
    upload, create, start = shared.writes
    assert upload[2]["checksum"] == hashlib.sha256(b"rootfs").hexdigest()
    assert create[2]["ostemplate"] == "local:vztmpl/" + name + ".tar.gz"
    assert create[2]["onboot"] == "1"
    assert start[1].endswith("/status/start")
    shared.configs[110]["description"] = "unrelated"
    assert shared.run("create", "resolver") == 1
    assert len(shared.writes) == 3


def test_refuse_unverified_or_modified_volume(shared):
    name = shared.container_images[0].name
    shared.containers = ()
    shared.archives.append(
        dict(volid="local:vztmpl/" + name + ".tar.gz", size=6, ctime=4567)
    )
    assert shared.run("image-ctl", "create", name) == 1
    assert shared.run("image-ctl", "delete", name) == 1
    assert not shared.writes
    shared.archives.clear()
    assert shared.run("image-ctl", "create", name) == 0
    shared.archives[0]["ctime"] += 1
    assert shared.run("image-ctl", "delete", name) == 1
    assert len(shared.writes) == 1
    shared.archives[0]["ctime"] -= 1
    assert shared.run("image-ctl", "delete", name) == 0
    assert not shared.archives


def test_generation_date():
    assert image_name(45, "vm", "20261225211203") == "fedora-45-vm-amd64-20261225211203"
    with pytest.raises(ConfigurationError):
        image_name(45, "lxc", "20260230000000")


@pytest.fixture
def created(shared):
    assert shared.run("image-ctl", "create", shared.container_images[0].name) == 0
    assert shared.run("create", "resolver") == 0
    shared.writes.clear()
    shared.allocation_steps.clear()
    return shared


def registered(ct):
    return RegisteredContainer(
        **{
            k: getattr(ct, k)
            for k in (
                "name",
                "node",
                "vmid",
                "address",
                "mac",
                "bridge",
                "vlan_id",
                "storage",
            )
        }
    )


def test_registered_power_without_template_or_plan(created, capsys):
    ct = registered(created.containers[0])
    created.containers = (ct,)
    created.container_images = ()
    capsys.readouterr()
    assert created.run("status", "resolver") == 0
    assert json.loads(capsys.readouterr().out)["state"] == "running"
    assert created.run("delete", "resolver") == 2
    assert created.run("create", "resolver") == 2
    assert created.run("start", "resolver") == 0
    assert not created.writes
    for action in ("stop", "stop", "start", "start"):
        assert created.run(action, "resolver") == 0
    assert created.allocation_steps == ["power", "power"]
    assert [r[1].split("/")[-1] for r in created.writes] == ["shutdown", "start"]
    assert created.writes[0][2]["forceStop"] == "0"


def test_incorrect_registration_and_pending_change_refuse_stop(created):
    ct = registered(created.containers[0])
    created.containers = (replace(ct, mac="bc:24:11:aa:bb:cc"),)
    assert created.run("stop", "resolver") == 1
    created.containers = (ct,)
    created.configs[110]["tags"] = "deprecated"
    assert created.run("stop", "resolver") == 1
    del created.configs[110]["tags"]
    created.pending = [{"key": "rootfs", "pending": "untrusted"}]
    assert created.run("stop", "resolver") == 1
    assert not created.writes


def test_retire_only_offline_owned_container(created):
    assert created.run("delete", "resolver") == 1
    created.running = False
    created.snapshots.append({"name": "keep"})
    assert created.run("delete", "resolver") == 1
    created.snapshots.pop()
    created.volumes.append(dict(vmid=110, volid="fast:other"))
    assert created.run("delete", "resolver") == 1
    created.volumes.pop()
    created.configs[110]["protection"] = 1
    assert created.run("delete", "resolver") == 1
    del created.configs[110]["protection"]
    assert not created.writes and created.binding == "bound"
    assert created.run("delete", "resolver") == 0
    assert created.binding == "released" and created.archives
    assert len(created.writes) == 1


def test_missing_container_requires_retirement_record(created):
    created.rows = [r for r in created.rows if r.get("vmid") != 110]
    assert created.run("delete", "resolver") == 1
    created.binding = "deleting"
    assert created.run("delete", "resolver") == 1
    created.volumes.clear()
    assert created.run("delete", "resolver") == 0
    assert not created.writes and created.binding == "released"
