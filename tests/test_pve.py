import base64
from urllib.parse import parse_qs

import httpx
import pytest
import yaml

from talos import cli, guests
from talos.errors import SynchronizationError

KEY = (
    "ssh-ed25519 "
    + base64.b64encode(
        b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32
    ).decode()
)


UUID = "a7eca24d-bae0-43d7-ace1-612907371697"
CONFIRM = "demo/node1/110/" + UUID


class Cluster:
    def __init__(self):
        self.cloud = {
            "templates": {
                "fc45": {
                    "node": "node1",
                    "storage": "fast",
                    "import_storage": "local",
                    "vmid": 9000,
                    "release": 45,
                    "build": "1.4",
                    "sha256": "a" * 64,
                }
            },
            "vms": {
                "worker": {
                    "template": "fc45",
                    "vmid": 110,
                    "cores": 2,
                    "memory_mib": 2048,
                    "disk_gib": 16,
                    "bridge": "vnet1",
                    "address": "192.0.2.10/24",
                    "gateway": "192.0.2.1",
                    "dns": ["192.0.2.2"],
                    "ssh_key": KEY,
                }
            },
        }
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
        self.requests = []
        self.secrets = []
        self.available = 100 * 1024**3

    def handler(self, req):
        self.requests.append(req)
        assert req.extensions["sni_hostname"] == "pve.example.org"
        assert req.headers["Authorization"] == "PVEAPIToken=token-id=token-secret"
        path = req.url.path.removeprefix("/api2/json")
        if req.method == "GET":
            data = self.read(path, req.url.params)
        else:
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            if req.method == "DELETE":
                form = dict(req.url.params)
            self.writes.append((req.method, path, form))
            data = self.write(path, form)
        return httpx.Response(200, json={"data": data})

    def read(self, path, params):
        if path == "/access/permissions":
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
                    "content": "images",
                    "avail": self.available,
                },
                {
                    "storage": "local",
                    "active": 1,
                    "content": "import",
                    "avail": self.available,
                },
            ]
        if path.endswith("/content"):
            return self.imports
        if path.endswith("/network"):
            return [{"iface": "vnet1", "active": "1"}]
        if path.endswith("/pending"):
            return self.pending
        if path.endswith("/config"):
            return self.configs[int(path.split("/")[-2])]
        if path.endswith("/status/current"):
            return {"status": "running" if self.running else "stopped"}
        if "/tasks/UPID:node1:" in path:
            return {"status": "stopped", "exitstatus": self.exitstatus}
        raise AssertionError(path)

    def write(self, path, data):
        if path.endswith("/download-url"):
            self.imports.append({"volid": "local:import/" + data["filename"]})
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
                "ide2": "fast:vm-110-cloudinit,media=cdrom",
            }
        elif path.endswith("/template"):
            self.configs[9000]["template"] = 1
        elif path.endswith("/resize"):
            assert data["digest"] == "first"
            self.configs[110].update(
                digest="resized", scsi0="fast:disk,size=" + data["size"]
            )
        elif path.endswith("/config"):
            assert data["digest"] == "resized"
            conf = self.configs[110]
            conf.update(data)
            for key in ("cores", "onboot", "ciupgrade"):
                conf[key] = int(data[key])
            conf["net0"] = data["net0"].replace("virtio,", "virtio=AA:BB:CC:DD:EE:FF,")
            return None
        elif path.endswith("/status/shutdown"):
            assert data["forceStop"] == "0"
            self.running = False
        elif path.endswith("/qemu/110"):
            assert not self.running
            assert data == {"purge": "0", "destroy-unreferenced-disks": "0"}
            self.rows = [r for r in self.rows if r.get("vmid") != 110]
            del self.configs[110]
        elif path.endswith("/status/start"):
            self.running = True
        else:
            raise AssertionError(path)
        return "UPID:node1:task:token-id:"


@pytest.fixture
def pve(environment):
    cluster = Cluster()
    del environment.config["registry"]
    environment.config["providers"]["proxmox"]["cloud"] = cluster.cloud

    def resolve(names):
        cluster.secrets.append(names)
        return dict(zip(names, ("token-id", "token-secret"), strict=True))

    def run(command, *args):
        environment.path.write_text(yaml.safe_dump(environment.config))
        return cli.main(command, ["--config", str(environment.path), *args])

    environment.provider.get_many = resolve
    environment.failure = cluster.handler
    cluster.run = run
    return cluster


def test_audit_and_status_need_no_registry_or_write_credentials(pve, capsys):
    assert pve.run("provider-status") == 0
    assert "hidden" not in capsys.readouterr().out
    assert pve.run("image-prepare", "fc45") == 0
    assert not pve.writes
    assert pve.secrets == [list(cli.SECRET_NAMES[:2])] * 2


def test_create_and_repeat_without_touching_existing_guests(pve, capsys):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    download = pve.writes[0][2]
    assert download["verify-certificates"] == "1"
    assert download["checksum"] == "a" * 64
    assert download["url"].endswith("/Fedora-Cloud-Base-Generic-45-1.4.x86_64.qcow2")
    assert pve.run("host-create", "worker") == 0
    assert len(pve.writes) == 3
    assert pve.run("host-create", "worker", "--apply") == 0
    assert [path.split("/")[-1] for _, path, _ in pve.writes] == [
        "download-url",
        "qemu",
        "template",
        "clone",
        "resize",
        "config",
        "start",
    ]
    assert pve.secrets[0][0] == "proxmox.template_token_id"
    assert pve.secrets[2][0] == "proxmox.vm_token_id"
    assert pve.writes[-2][2]["sshkeys"].startswith("ssh-ed25519%20")
    assert pve.writes[-2][2]["ciuser"] == "ops"
    pve.running = False
    assert pve.run("host-create", "worker", "--apply") == 0
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    assert len(pve.writes) == 7
    assert not pve.running
    out = capsys.readouterr().out
    assert "UNCHANGED" in out and "token-" not in out and KEY not in out


@pytest.mark.parametrize(
    "field,value",
    [
        ("vmid", 9000),
        ("cores", True),
        ("disk_gib", -1),
        ("address", "192.0.2.0/24"),
        ("gateway", "192.0.3.1"),
        ("ssh_key", KEY + "\n" + KEY),
        ("ssh_key", "private"),
        ("bridge", "br0,tag=10"),
        ("unexpected", 1),
        ("template", "unknown"),
    ],
)
def test_invalid_input_stops_before_secrets_and_io(pve, field, value):
    pve.cloud["vms"]["worker"][field] = value
    assert pve.run("host-create", "worker", "--apply") == 2
    assert not pve.secrets and not pve.requests


def test_duplicate_allocation_address(pve):
    pve.cloud["vms"]["worker2"] = {**pve.cloud["vms"]["worker"], "vmid": 111}
    assert pve.run("host-create", "worker", "--apply") == 2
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
        pve.imports = [{"volid": f"local:import/fedora-9000-{'a' * 64}.qcow2"}]
    else:
        pve.rows.append(
            {
                "type": "lxc",
                "node": "node1",
                "vmid": 9000 if cause == "vmid" else 999,
                "name": "fc45" if cause == "name" else "old",
            }
        )
    assert pve.run("image-prepare", "fc45", "--apply") == 1
    assert not pve.writes


@pytest.mark.parametrize(
    "cause", ["pending", "drift", "ip", "shrink", "network", "injected"]
)
def test_clone_refuses_unsafe_source_or_target(pve, cause):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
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
        pve.cloud["vms"]["worker"]["bridge"] = "absent"
    else:
        pve.configs[9000]["cicustom"] = "local:snippets/override"
    assert pve.run("host-create", "worker", "--apply") == 1
    assert len(pve.writes) == 3


def test_address_reserved_while_cloning_leaves_an_offline_guest(pve, monkeypatch):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    write = pve.write

    def reserve(path, data):
        if path.endswith("/clone"):
            pve.rows.append(
                {"type": "qemu", "node": "node1", "vmid": 222, "name": "other"}
            )
            pve.configs[222] = {"ipconfig0": "ip=192.0.2.10/24"}
        return write(path, data)

    monkeypatch.setattr(pve, "write", reserve)
    assert pve.run("host-create", "worker", "--apply") == 1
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
    assert pve.run("image-prepare", "fc45", "--apply") == 1
    assert not pve.writes


def test_write_credentials_never_fall_back_to_audit(pve, environment):
    environment.provider.get_many = lambda names: {names[0]: "id"}
    assert pve.run("image-prepare", "fc45", "--apply") == 2
    assert not pve.requests


def test_ambiguous_start_cannot_restart_a_previously_created_guest(pve, monkeypatch):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    write = pve.write

    def timeout(path, data):
        if path.endswith("/start"):
            raise httpx.ReadTimeout("token-secret")
        return write(path, data)

    monkeypatch.setattr(pve, "write", timeout)
    assert pve.run("host-create", "worker", "--apply") == 1
    assert pve.run("host-create", "worker", "--apply") == 0
    assert len(pve.writes) == 7
    assert not pve.running


def test_failed_download_never_retries_or_deletes(pve, capsys):
    pve.exitstatus = "error: token-secret"
    assert pve.run("image-prepare", "fc45", "--apply") == 1
    assert pve.run("image-prepare", "fc45", "--apply") == 1
    assert len(pve.writes) == 1
    assert "token-secret" not in capsys.readouterr().err


def test_unknown_task_outcome_has_a_deadline(monkeypatch):
    times = iter([0, 1801])
    monkeypatch.setattr(guests.time, "monotonic", lambda: next(times))
    api = type("API", (), {"call": lambda *args, **kwargs: "UPID:node1:one:"})
    with pytest.raises(SynchronizationError, match="timed out"):
        guests.task(api, "node1", "/start")


@pytest.mark.parametrize(
    "args", [("host-create", "worker", "--app"), ("provider-status", "--apply")]
)
def test_rejects_invalid_apply_arguments(pve, args):
    with pytest.raises(SystemExit) as exc:
        pve.run(*args)
    assert exc.value.code == 2
    assert not pve.requests and not pve.secrets


@pytest.mark.parametrize("operation", ["host-delete", "host-retire"])
def test_apply_requires_explicit_confirmation_before_provider_access(pve, operation):
    pve.cloud["vms"]["worker"]["operations"] = {"services": {}, "retirement": "backup"}
    assert pve.run(operation, "worker", "--apply") == 2
    assert not pve.requests and not pve.secrets


@pytest.fixture
def allocated(pve):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    assert pve.run("host-create", "worker", "--apply") == 0
    pve.policy = pve.cloud["vms"]["worker"]["operations"] = {"services": {}}
    pve.writes.clear()
    return pve


def test_retry_after_interrupted_resize_never_reclones(pve, monkeypatch):
    assert pve.run("image-prepare", "fc45", "--apply") == 0
    write = pve.write

    def lost(path, data):
        result = write(path, data)
        if path.endswith("/resize"):
            raise httpx.ReadTimeout("reply lost")
        return result

    monkeypatch.setattr(pve, "write", lost)
    assert pve.run("host-create", "worker", "--apply") == 1
    assert pve.run("host-create", "worker", "--apply") == 0
    assert [p.split("/")[-1] for _, p, _ in pve.writes[3:]] == [
        "clone",
        "resize",
        "config",
        "start",
    ]


def test_shutdown_requires_explicit_membership_and_rechecks_power(allocated):
    pve = allocated
    del pve.policy["services"]
    assert pve.run("host-stop", "worker", "--apply") == 2
    pve.policy["services"] = {}
    assert pve.run("host-stop", "worker") == 0
    assert not pve.writes
    for name in ("host-stop", "host-stop", "host-start", "host-start"):
        assert pve.run(name, "worker", "--apply") == 0
    assert [path.split("/")[-1] for _, path, _ in pve.writes] == ["shutdown", "start"]


def test_build_delegates_verified_host_and_aborts_before_monitoring(
    allocated, monkeypatch
):
    from talos import recipes

    pve = allocated
    pve.policy["components"] = ["dns-recursive", "monitoring"]
    pve.policy["dns_zone"] = "example.test."
    calls = []

    def invoke(atlas, command, *args, timeout):
        assert command == "provision" and args[2:] == (
            "--limit",
            "worker",
            "--address",
            "192.0.2.10",
            "--machine-id",
            UUID,
        )
        calls.append(args[1])
        if args[1] == "dns-recursive":
            raise SynchronizationError("failed")

    monkeypatch.setattr(recipes, "invoke", invoke)
    assert pve.run("host-build", "worker") == 0
    assert not calls
    assert pve.run("host-build", "worker", "--apply") == 1
    assert calls == ["foundation", "dns-recursive"]
    pve.running = False
    assert pve.run("host-build", "worker", "--apply") == 1
    assert len(calls) == 2 and not pve.writes


def test_all_services_must_be_drained(allocated, monkeypatch):
    from talos.services import AtlasService, State

    pve = allocated
    pve.policy["services"] = {
        name: {"type": "atlas", "command": "traffic"} for name in ("blue", "green")
    }
    for busy in [State(True, False, True), State(False, False, True)]:
        monkeypatch.setattr(
            AtlasService,
            "state",
            lambda self, busy=busy: (
                busy if self.args[0] == "green" else State(False, True, False)
            ),
        )
        assert pve.run("host-stop", "worker", "--apply") == 1
        assert pve.running and not pve.writes


@pytest.mark.parametrize(
    "reason",
    [
        "running",
        "protected",
        "backup",
        "replaced",
        "changed-during-verification",
        "extra-volume",
    ],
)
def test_delete_fails_closed(allocated, reason, monkeypatch):
    from talos import recipes

    pve = allocated
    pve.running = reason == "running"
    pve.policy["retirement"] = "backup"
    conf = pve.configs[110]
    if reason == "protected":
        conf["protection"] = 1
    if reason == "extra-volume":
        conf["unused0"] = "fast:another-disk"
    if reason == "replaced":
        conf["smbios1"] = "uuid=" + UUID[::-1]

    def verify(*args, **kwargs):
        if reason == "backup":
            raise SynchronizationError("no backup")
        if reason == "changed-during-verification":
            conf["description"] = "other"

    monkeypatch.setattr(recipes, "invoke", verify)
    assert pve.run("host-delete", "worker", "--confirm", CONFIRM, "--apply") == 1
    assert not pve.writes


def test_retirement_recovers_after_cleanup_failure(allocated, monkeypatch):
    from talos import recipes

    pve = allocated
    pve.policy["retirement"] = "retirement"
    calls = []

    def invoke(atlas, command, action, identity, address, *, timeout):
        assert identity == CONFIRM and address == "192.0.2.10"
        calls.append(action)
        if action == "unregister" and calls.count("unregister") == 1:
            raise SynchronizationError("interrupted")

    monkeypatch.setattr(recipes, "invoke", invoke)
    assert pve.run("host-retire", "worker") == 0
    assert calls == ["authorize"] and not pve.writes
    calls.clear()
    assert pve.run("host-retire", "worker", "--confirm", CONFIRM, "--apply") == 1
    assert calls == [
        "authorize",
        "preserve",
        "verify-backup",
        "verify-retirement",
        "unregister",
    ]
    assert pve.run("host-retire", "worker", "--confirm", CONFIRM, "--apply") == 0
    assert calls[5:] == ["verify-retirement", "unregister", "release"]
    assert [method for method, _, _ in pve.writes] == ["POST", "DELETE"]
    assert pve.run("host-delete", "worker", "--confirm", CONFIRM, "--apply") == 0
    assert len(pve.writes) == 2


def test_retirement_policy_failure_precedes_shutdown(allocated, monkeypatch):
    from talos import recipes

    pve = allocated
    pve.policy["retirement"] = "backup"

    def denied(atlas, command, action, *args, **kwargs):
        assert action == "authorize"
        raise SynchronizationError("policy refused")

    monkeypatch.setattr(recipes, "invoke", denied)
    assert pve.run("host-retire", "worker", "--confirm", CONFIRM, "--apply") == 1
    assert not pve.writes and pve.running
