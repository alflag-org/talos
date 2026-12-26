"""Exercise both authenticated host-key transports without contacting a guest."""

import base64
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from talos import OperationError, bootstrap, host_public_key
from talos.proxmox import Proxmox

KEY = (
    "ssh-ed25519 "
    + base64.b64encode(
        b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32
    ).decode()
)


def test_ssh_file_from_agent_only_after_it_is_ready(monkeypatch):
    attempts = []

    def agent(request):
        assert request.url.path == "/api2/json/nodes/demo/qemu/116/agent/file-read"
        assert request.url.params["file"] == "/etc/ssh/ssh_host_ed25519_key.pub"
        attempts.append(request.method)
        if len(attempts) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"data": {"content": KEY + " root@guest\n"}})

    monkeypatch.setattr(
        bootstrap, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)
    )
    with httpx.Client(
        base_url="https://provider", transport=httpx.MockTransport(agent)
    ) as client:
        assert host_public_key(Proxmox(client), "demo", "qemu", 116) == KEY
    assert attempts == ["GET", "GET"]


@pytest.mark.parametrize(
    "reply",
    [
        {"content": KEY, "truncated": 1},
        {"content": KEY + "\n" + KEY},
        {"content": "not-a-key"},
        {"content": "ssh-ed25519 invalid"},
    ],
)
def test_reject_ambiguous_or_invalid_keys(reply):
    api = SimpleNamespace(get=lambda *a, **k: reply)
    with pytest.raises(OperationError):
        host_public_key(api, "demo", "qemu", 116)


def test_guest_agent_timeout(monkeypatch):
    ticks = iter([0, 1, 2, 301])
    monkeypatch.setattr(
        bootstrap,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None),
    )

    def unavailable(*args, **kwargs):
        raise OperationError("guest agent not ready")

    with pytest.raises(OperationError, match="timeout"):
        host_public_key(SimpleNamespace(get=unavailable), "demo", "qemu", 116)


@pytest.fixture(params=[5901, "5901"])
def console(request):
    port = request.param

    def handler(request):
        if request.method == "GET":
            assert request.url.path == "/api2/json/nodes/demo/lxc/116/config"
            return httpx.Response(200, json={"data": {"cmode": "tty"}})
        assert (
            request.method == "POST"
            and request.url.path == "/api2/json/nodes/demo/lxc/116/termproxy"
        )
        return httpx.Response(
            200,
            json={
                "data": {
                    "user": "test@pve!test",
                    "ticket": "secret:ticket",
                    "port": port,
                }
            },
        )

    with httpx.Client(
        base_url="https://provider:8006",
        headers={"Authorization": "test-auth"},
        transport=httpx.MockTransport(handler),
    ) as client:
        yield Proxmox(client, "example.org")


def test_console_joins_frames_and_sends_only_the_authentication_record(
    console, monkeypatch
):
    sent = []
    frames = iter(
        [
            b"OKlogin: TALOS-HOST-KEY not-a-key\nTALOS-H",
            b"OST-KEY " + KEY.encode(),
            b"\r\n",
        ]
    )

    @contextmanager
    def terminal(url, **kwargs):
        assert (
            url
            == "wss://provider:8006/api2/json/nodes/demo/lxc/116/vncwebsocket?port=5901&vncticket=secret%3Aticket"
        )
        assert kwargs["server_hostname"] == "example.org"
        assert kwargs["additional_headers"] == {"Authorization": "test-auth"}
        assert kwargs["proxy"] is None
        assert kwargs["logger"].disabled
        yield SimpleNamespace(recv=lambda **_: next(frames), send=sent.append)

    monkeypatch.setattr(bootstrap, "connect", terminal)
    assert host_public_key(console, "demo", "lxc", 116) == KEY
    assert sent == ["test@pve!test:secret:ticket\n"]


def test_console_failure_hides_authentication_material(console, monkeypatch):
    def fail(url, **kwargs):
        raise RuntimeError(f"{url} {kwargs}")

    monkeypatch.setattr(bootstrap, "connect", fail)
    with pytest.raises(OperationError) as caught:
        host_public_key(console, "demo", "lxc", 116)
    assert "secret" not in str(caught.value) and "test-auth" not in str(caught.value)


def test_never_open_a_shell_console():
    with pytest.raises(OperationError, match="shell"):
        host_public_key(
            SimpleNamespace(get=lambda *a, **k: {"cmode": "shell"}), "demo", "lxc", 116
        )
