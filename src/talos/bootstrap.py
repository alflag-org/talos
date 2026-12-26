"""Read the SSH public host key through the authenticated guest management channel."""

import logging
import time
from urllib.parse import urlencode

from websockets.sync.client import connect

from .cloud import label, number, public_key
from .errors import ConfigurationError, OperationError, check

_KEY_FILE = "/etc/ssh/ssh_host_ed25519_key.pub"
_MARKER = b"TALOS-HOST-KEY "


def _ed25519(value):
    try:
        if not isinstance(value, str) or not value.startswith("ssh-ed25519 "):
            raise ValueError
        return public_key(value)
    except ValueError:
        raise OperationError("invalid SSH host public key") from None


def _agent_key(api, path, deadline):
    while time.monotonic() < deadline:
        try:
            result = api.get(path + "/agent/file-read", file=_KEY_FILE, count=1024)
        except OperationError:
            # QGA and ssh-keygen start independently on first boot.
            time.sleep(min(3, max(0, deadline - time.monotonic())))
            continue
        check(
            isinstance(result, dict) and not result.get("truncated"),
            "invalid guest-agent key response",
        )
        return _ed25519(result.get("content"))
    raise OperationError("guest agent did not provide an SSH host key before timeout")


def _read_announcement(socket, deadline):
    # The initial OK and guest output can share a frame. Keep only incomplete lines.
    stream = socket.recv(timeout=10, decode=False)
    check(stream.startswith(b"OK"), "terminal authentication failed")
    stream = stream[2:]
    next_ping = time.monotonic() + 25
    while True:
        *lines, stream = stream.split(b"\n")
        for line in lines:
            if line.startswith(_MARKER):
                return _ed25519(line[len(_MARKER) :].rstrip(b"\r").decode("ascii"))
        check(len(stream) < 65536, "invalid console line")
        now = time.monotonic()
        check(now < deadline, "guest did not announce an SSH host key before timeout")
        if now >= next_ping:
            socket.send("2")
            next_ping = now + 25
        try:
            stream += socket.recv(timeout=min(deadline, next_ping) - now, decode=False)
        except TimeoutError:
            continue


def _console_key(api, path, deadline):
    check(
        api.get(path + "/config", current=1).get("cmode", "tty") in {"tty", "console"},
        "refusing a shell console during bootstrap",
    )
    data = api.call("POST", path + "/termproxy")
    # Keep the temporary ticket and API authorization inside the TLS connection.
    # Library debug logs otherwise include the request target and handshake headers.
    logger = logging.Logger("talos.console")
    logger.disabled = True
    try:
        port, user, ticket = data["port"], data["user"], data["ticket"]
        if isinstance(port, str) and port.isascii() and port.isdecimal():
            port = int(port)
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or not all(
                isinstance(v, str) and v and v.isprintable() for v in (user, ticket)
            )
            or ":" in user
            or api.client.base_url.scheme != "https"
        ):
            raise ValueError
        url = api.client.base_url.copy_with(
            scheme="wss",
            path="/api2/json" + path + "/vncwebsocket",
            query=urlencode(dict(port=port, vncticket=ticket)).encode("ascii"),
        )
        with connect(
            str(url),
            server_hostname=api.extensions.get("sni_hostname"),
            subprotocols=["binary"],
            proxy=None,
            compression=None,
            logger=logger,
            open_timeout=10,
            close_timeout=3,
            max_size=65536,
            additional_headers={"Authorization": api.client.headers["authorization"]},
        ) as socket:
            socket.send(f"{user}:{ticket}\n")
            return _read_announcement(socket, deadline)
    except Exception:
        raise OperationError(
            "could not verify the SSH host key via the guest console"
        ) from None


def host_public_key(api, node, kind, vmid):
    """Call after identity verification. Never accept a key supplied by SSH alone."""
    label(node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
    number(vmid, 100, 999999999, "vmid")
    path = f"/nodes/{node}/{kind}/{vmid}"
    deadline = time.monotonic() + 300
    if kind == "qemu":
        return _agent_key(api, path, deadline)
    if kind == "lxc":
        return _console_key(api, path, deadline)
    raise ConfigurationError("unsupported guest platform")
