import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from talos import cli, recipes, services
from talos.errors import ConfigurationError, SynchronizationError
from talos.runner import Run
from talos.services import HAProxy

MACHINE = "92bd45a2-b69d-4a1f-8fc9-09eeafdd14f6"


@pytest.fixture
def managed(environment):
    host = {
        "address": "192.0.2.44",
        "uuid": MACHINE,
        "operations": {
            "services": {"web": {"type": "atlas", "command": "web-routing"}}
        },
    }
    environment.config = {
        "providers": {"rack": {"type": "managed", "machines": {"machine": host}}}
    }

    def run(command, *args):
        environment.path.write_text(yaml.safe_dump(environment.config))
        return cli.main("host-ctl", [command, *args])

    return run


def test_command_paths_match_their_recipes(monkeypatch, capsys):
    root = Path(__file__).parents[1] / "commands"
    entries = {
        "-".join(path.relative_to(root).with_suffix("").parts): path
        for path in root.rglob("*.py")
    }
    assert entries.keys() == {
        "host-ctl",
        "provider-status",
        "image-prepare",
        "registry-sync",
    }
    for name, path in entries.items():
        monkeypatch.setattr(sys, "argv", [str(path), "--help"])
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(path), run_name="__main__")
        assert result.value.code == 0
        assert f"usage: {name} " in capsys.readouterr().out


def test_service_cannot_invoke_a_talos_command(managed, environment):
    machine = environment.config["providers"]["rack"]["machines"]["machine"]
    machine["operations"]["services"]["web"]["command"] = "host-ctl"
    assert managed("out", "machine") == 2


def test_physical_scope_rejects_vm_operations_and_ambiguous_choice(
    managed, environment
):
    for action in ("start", "stop", "delete"):
        assert managed(action, "machine") == 2
    assert managed("create", "unknown") == 2
    environment.config["providers"]["other"] = environment.config["providers"]["rack"]
    assert managed("create", "machine") == 2
    assert not environment.requests


def test_service_replay_is_read_only_after_transition(managed, monkeypatch):
    state = {
        "service": "web",
        "target": "rack/" + MACHINE,
        "active": False,
        "drained": True,
        "healthy": True,
    }
    writes = []

    def invoke(argv, **options):
        assert argv[1:5] == ["run", "--timeout", "60", "web-routing"]
        assert argv[6:] == ["web", "rack/" + MACHINE, "192.0.2.44"]
        action = argv[5]
        if action != "status":
            writes.append(action)
            state.update(active=action == "admit", drained=action == "withdraw")
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(state).encode())

    monkeypatch.setattr(services.subprocess, "run", invoke)
    for action in ("in", "in", "out", "out"):
        assert managed(action, "machine") == 0
    assert writes == ["admit", "withdraw"]


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"target": "elsewhere"},
        {"healthy": False},
        {"drained": "false"},
        {"active": True, "drained": True},
    ],
)
def test_service_refusal_prevents_admission(managed, invalid, monkeypatch):
    calls = []

    def invoke(atlas, command, action, *args, **kwargs):
        calls.append(action)
        data = dict(
            service="web",
            target="rack/" + MACHINE,
            active=False,
            healthy=True,
            drained=True,
        )
        data.update(invalid)
        return json.dumps(data) if invalid else "invalid JSON"

    monkeypatch.setattr(services, "invoke", invoke)
    assert managed("in", "machine") == 1
    assert calls == ["status"]


def test_driver_failure_is_redacted(managed, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "secret", stderr=b"token")

    monkeypatch.setattr(services.subprocess, "run", fail)
    assert managed("out", "machine") == 1
    output = capsys.readouterr()
    assert "secret" not in output.err and "token" not in output.err
    assert "FAILED traffic.preflight" in output.out


def test_haproxy_checks_identity_and_waits_for_stable_health(monkeypatch):
    settings = dict(
        type="haproxy",
        socket="/run/lab.sock",
        backend="web",
        server="node",
        port=8080,
        health_path="/health",
    )
    member = HAProxy(settings, "192.0.2.44")

    def observed(state, connections=0, addr="192.0.2.44"):
        monkeypatch.setattr(
            member,
            "request",
            lambda line: (
                f"# pxname,svname,status,scur,addr\nweb,node,{state},{connections},{addr}:8080\n"
            ),
        )
        return member.state()

    assert not observed("UP 1/3").healthy
    assert observed("UP").healthy
    assert not observed("MAINT", 1).drained
    assert observed("MAINT").drained
    with pytest.raises(SynchronizationError):
        observed("UP", addr="192.0.2.45")
    with pytest.raises(SynchronizationError):
        observed("UNKNOWN")


def test_workflow_stops_on_error_and_rejects_duplicate_steps():
    events = []
    run = Run(preview=False, emit=events.append)
    with pytest.raises(RuntimeError):
        with run.step("application.install"):
            raise RuntimeError("private")
    assert events[-1].startswith("FAILED application.install")
    with pytest.raises(ConfigurationError), run.step("application.install"):
        pytest.fail("duplicate executed")
    with pytest.raises(ConfigurationError):
        run.write("unsafe", pytest.fail)


@pytest.mark.parametrize("result", ["valid", "servfail", "wrong-zone", "missing-ra"])
def test_dns_acceptance_uses_direct_response(monkeypatch, result):
    import dns.flags
    import dns.message
    import dns.query
    import dns.rcode
    import dns.rrset

    def response(query, server, timeout):
        assert server == "192.0.2.24" and query.flags & dns.flags.RD
        reply = dns.message.make_response(
            query, recursion_available=result != "missing-ra"
        )
        if result == "servfail":
            reply.set_rcode(dns.rcode.SERVFAIL)
        owner = "wrong.test." if result == "wrong-zone" else "example.test."
        reply.answer.append(
            dns.rrset.from_text(
                owner, 60, "IN", "SOA", "ns.test. hostmaster.test. 1 2 3 4 5"
            )
        )
        return reply, False

    monkeypatch.setattr(dns.query, "udp_with_fallback", response)
    if result == "valid":
        services.probe_dns("192.0.2.24", "example.test.", recursive=True)
    else:
        with pytest.raises(SynchronizationError):
            services.probe_dns("192.0.2.24", "example.test.", recursive=True)


def test_physical_create_resolves_provider_and_uses_authoritative_membership(
    managed, environment, monkeypatch
):
    environment.config["providers"]["other"] = {
        "type": "proxmox",
        "url": "https://example.test",
        "cluster": "lab",
    }
    machine = environment.config["providers"]["rack"]["machines"]["machine"]
    ops = machine["operations"]
    ops["on_create"] = "serving"
    calls = []

    def provision(atlas, command, *args, **kwargs):
        assert command == "provision" and args[-1] == MACHINE

    state = dict(
        service="web",
        target="rack/" + MACHINE,
        active=False,
        healthy=True,
        drained=True,
    )

    def route(atlas, command, action, *args, **kwargs):
        if action == "status":
            return json.dumps(state)
        calls.append(action)
        state.update(
            active=action == "admit", drained=action == "withdraw", initial=False
        )

    monkeypatch.setattr(recipes, "invoke", provision)
    monkeypatch.setattr(services, "invoke", route)
    assert managed("create", "machine") == 1
    state["initial"] = True
    assert managed("create", "machine") == 0
    assert managed("out", "machine") == 0
    assert managed("create", "machine") == 0
    assert calls == ["admit", "withdraw"]
    assert not environment.requests
