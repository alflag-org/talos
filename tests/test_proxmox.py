import json

import pytest

from talos.errors import OperationError
from talos.http import client
from talos.proxmox import Proxmox, boot_disk_mib, cpu_count, memory_mib


def test_tls_server_name_verifies_certificate_and_rejects_wrong_name(
    tmp_path, monkeypatch
):
    import ssl
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    certificate, key = tmp_path / "certificate.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-subj",
            "/CN=api.example.test",
            "-addext",
            "subjectAltName=DNS:api.example.test",
        ],
        check=True,
        capture_output=True,
    )
    trust = ssl.create_default_context(cafile=str(certificate))
    monkeypatch.setattr(ssl, "create_default_context", lambda **kwargs: trust)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = (
                {"/": {"Sys.Audit": 1, "VM.Audit": 1}}
                if "permissions" in self.path
                else [{"type": "node", "node": "pve-a"}]
            )
            body = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with client(f"https://127.0.0.1:{server.server_port}", {}) as transport:
                rows = Proxmox(transport, "api.example.test").resources()
                assert rows == [{"type": "node", "node": "pve-a"}]
                with pytest.raises(OperationError):
                    Proxmox(transport, "wrong.example.test").resources()
                assert not transport.follow_redirects
                assert transport.timeout.connect == 10
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_qemu_capacity_uses_active_cpu_and_memory_and_only_the_boot_disk():
    config = {
        "sockets": 2,
        "cores": 4,
        "vcpus": 6,
        "memory": "current=8192,max=16384",
        "scsi0": "fast:vm-111-disk-0,size=8.5G",
        "ide2": "fast:vm-111-cloudinit,media=cdrom,size=4M",
    }
    assert cpu_count(config) == 6
    assert memory_mib(config) == 8192
    assert boot_disk_mib(config) == 8704


@pytest.mark.parametrize(
    "device",
    [
        "fast:vm-111-disk-0",
        "fast:vm-111-cloudinit,size=4M",
        "fast:disk,media=cdrom,size=8G",
        "fast:disk,size=0",
    ],
)
def test_unusable_boot_disk_is_rejected(device):
    with pytest.raises(OperationError):
        boot_disk_mib({"scsi0": device})
