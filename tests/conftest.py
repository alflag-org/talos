from types import SimpleNamespace

import httpx
import pytest

from talos import Infrastructure, cli, targets


@pytest.fixture
def environment(tmp_path, monkeypatch):
    state = SimpleNamespace(
        path=tmp_path / "operation.lock", provider=SimpleNamespace(), requests=[]
    )

    def build(action=None, host=None):
        return Infrastructure(
            state.providers(), atlas="/bin/atlas", secrets=state.provider.get_many
        )

    state.build = build
    state.provider.get_many = lambda names: pytest.fail("unexpected secret request")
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
