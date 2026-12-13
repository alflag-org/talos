from types import SimpleNamespace

import httpx
import pytest

from talos import cli, targets


@pytest.fixture
def environment(tmp_path, monkeypatch):
    state = SimpleNamespace(
        path=tmp_path / "config.yml", provider=SimpleNamespace(), requests=[]
    )
    monkeypatch.setattr(cli, "CONFIG_PATH", state.path)
    monkeypatch.setattr(cli, "load_provider", lambda: state.provider)
    monkeypatch.setattr(targets, "require_commands", lambda atlas, names: None)

    def handler(request):
        state.requests.append(request)
        return state.handler(request)

    def client(url, headers):
        return httpx.Client(
            base_url=url, headers=headers, transport=httpx.MockTransport(handler)
        )

    monkeypatch.setattr(cli, "client", client)
    return state
