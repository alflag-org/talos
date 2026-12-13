"""Per-instance service admission. The routing system owns membership."""

import csv
import io
import json
import re
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx

from .errors import ConfigurationError, SynchronizationError


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9-]{0,62}", value):
        raise ConfigurationError("invalid instance or service identifier")
    return value


def command(value):
    if identifier(value) in {
        "host-ctl",
        "image-prepare",
        "provider-status",
        "provision",
        "registry-sync",
    }:
        raise ConfigurationError("invalid or recursive Atlas adapter")
    return value


def require_commands(atlas, names):
    """Check the deployed catalog before a workflow can leave partial infrastructure."""
    if not names:
        return
    try:
        result = subprocess.run(
            [atlas, "command", "list"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        available = result.stdout.decode("utf-8").splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise ConfigurationError("Atlas command catalog is unavailable") from None
    missing = names.difference(available)
    if missing:
        raise ConfigurationError(
            "missing Atlas commands: " + ", ".join(sorted(missing))
        )


def invoke(atlas, name, *args, timeout=60, capture=False):
    """Use the Atlas supervisor for deadlines and the consumer process group."""
    try:
        result = subprocess.run(
            [atlas, "run", "--timeout", str(timeout), name, *args],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        raise SynchronizationError(
            f"Atlas command {name} failed or timed out"
        ) from None
    return result.stdout


@dataclass(frozen=True)
class State:
    active: bool
    drained: bool
    healthy: bool
    initial: bool | None = None


class AtlasService:
    """Bridge to a trusted Atlas command implementing service-specific operations."""

    def __init__(self, atlas, settings, service, host):
        if set(settings) != {"type", "command"}:
            raise ConfigurationError("invalid Atlas service binding")
        self.atlas = atlas
        self.command = command(settings["command"])
        self.args = (service, host.external_id, host.address)

    def state(self):
        raw = invoke(self.atlas, self.command, "status", *self.args, capture=True)
        try:
            data = json.loads(raw)
            initial = data.pop("initial", None) if isinstance(data, dict) else None
            if (
                not isinstance(data, dict)
                or set(data) != {"service", "target", "active", "drained", "healthy"}
                or (initial is not None and type(initial) is not bool)
                or (initial and not data["drained"])
                or (data["service"], data["target"]) != self.args[:2]
                or any(
                    type(data[k]) is not bool for k in ("active", "drained", "healthy")
                )
                or (data["active"] and data["drained"])
            ):
                raise ValueError
            return State(data["active"], data["drained"], data["healthy"], initial)
        except (TypeError, ValueError, KeyError):
            raise SynchronizationError("invalid service status or identity") from None

    def ready(self, state):
        if not state.healthy:
            raise SynchronizationError("service readiness or telemetry failed")

    def set_active(self, active):
        invoke(self.atlas, self.command, "admit" if active else "withdraw", *self.args)


class HAProxy:
    """One pre-existing HAProxy server on a local Runtime API socket."""

    def __init__(self, settings, address):
        if set(settings) != {
            "type",
            "socket",
            "backend",
            "server",
            "port",
            "health_path",
        }:
            raise ConfigurationError("invalid HAProxy service binding")
        self.path = settings["socket"]
        self.backend = identifier(settings["backend"])
        self.server = identifier(settings["server"])
        port = settings["port"]
        health = settings["health_path"]
        if (
            not isinstance(self.path, str)
            or not Path(self.path).is_absolute()
            or type(port) is not int
            or not 1 <= port <= 65535
            or not isinstance(health, str)
            or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", health)
        ):
            raise ConfigurationError("invalid HAProxy socket or health endpoint")
        self.endpoint = f"{address}:{port}"
        self.health = f"http://{self.endpoint}{health}"

    def request(self, line):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(5)
                sock.connect(self.path)
                sock.sendall((line + "\n").encode("ascii"))
                sock.shutdown(socket.SHUT_WR)
                with sock.makefile("rb") as stream:
                    data = stream.read(4 * 1024 * 1024)
                    if len(data) < 4 * 1024 * 1024:
                        return data.decode("utf-8")
        except (OSError, UnicodeError):
            pass
        raise SynchronizationError("HAProxy runtime request failed")

    def state(self):
        rows = csv.DictReader(io.StringIO(self.request("show stat").removeprefix("# ")))
        matches = [
            row
            for row in rows
            if row.get("pxname") == self.backend and row.get("svname") == self.server
        ]
        if len(matches) != 1 or matches[0].get("addr") != self.endpoint:
            raise SynchronizationError("HAProxy member identity mismatch")
        row = matches[0]
        status = row.get("status")
        if (
            not re.fullmatch(r"MAINT|(?:UP|DOWN)(?: [0-9]+/[0-9]+)?", status or "")
            or not (row.get("scur") or "").isdecimal()
        ):
            raise SynchronizationError("ambiguous HAProxy server state")
        disabled = status == "MAINT"
        return State(not disabled, disabled and int(row["scur"]) == 0, status == "UP")

    def ready(self, state):
        try:
            response = httpx.get(
                self.health, timeout=5, trust_env=False, follow_redirects=False
            )
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        raise SynchronizationError("direct member health probe failed")

    def set_active(self, active):
        mode = "ready" if active else "maint"
        if self.request(
            f"set server {self.backend}/{self.server} state {mode}"
        ).strip():
            raise SynchronizationError("HAProxy rejected the change")


def bindings(atlas, host):
    settings = host.operations.get("services")
    if not isinstance(settings, dict):
        raise ConfigurationError("invalid service bindings")
    services = {}
    for name, spec in settings.items():
        identifier(name)
        if not isinstance(spec, dict):
            raise ConfigurationError("invalid service settings")
        match spec.get("type"):
            case "atlas":
                services[name] = AtlasService(atlas, spec, name, host)
            case "haproxy":
                services[name] = HAProxy(spec, host.address)
            case _:
                raise ConfigurationError("unsupported service provider")
    return services


def validate_zone(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+", value)
        or len(value) > 254
    ):
        raise ConfigurationError("expected an absolute DNS probe zone")


def probe_dns(address, zone, *, recursive):
    """Query this member directly. A successful UDP exchange can carry SERVFAIL."""
    import dns.exception
    import dns.flags
    import dns.message
    import dns.query
    import dns.rcode
    import dns.rdatatype

    query = dns.message.make_query(zone, "SOA", flags=dns.flags.RD if recursive else 0)
    try:
        reply, _ = dns.query.udp_with_fallback(query, address, timeout=5)
    except (OSError, dns.exception.DNSException):
        raise SynchronizationError("DNS member query failed") from None
    required = dns.flags.RA if recursive else dns.flags.AA
    if (
        reply.rcode() != dns.rcode.NOERROR
        or not reply.flags & required
        or not any(
            rr.name == query.question[0].name and rr.rdtype == dns.rdatatype.SOA
            for rr in reply.answer
        )
    ):
        raise SynchronizationError("DNS member did not return the required SOA answer")
