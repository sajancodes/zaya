"""Home Assistant client + action: allowlist, config, dispatch."""
import pytest

import actions.home_assistant as ha_action
from core.home_assistant import HomeAssistantClient


class FakeClient(HomeAssistantClient):
    def __init__(self):
        super().__init__(base_url="http://ha.local:8123", token="test-token")
        self.calls = []

    def _request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "/api/":
            return {"message": "API running"}
        if path == "/api/states":
            return [
                {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen"}},
                {"entity_id": "sensor.temp", "state": "21.5", "attributes": {"friendly_name": "Temp"}},
                {"entity_id": "lock.front_door", "state": "locked", "attributes": {}},
            ]
        if path.startswith("/api/states/"):
            return {"entity_id": path.rsplit("/", 1)[-1], "state": "on", "attributes": {}}
        if path.startswith("/api/services/"):
            return [{"entity_id": payload["entity_id"], "state": "on"}]
        raise AssertionError(f"unexpected path {path}")


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(ha_action, "get_home_assistant", lambda: client)
    return client


def test_status_unconfigured(monkeypatch):
    monkeypatch.setattr(ha_action, "get_home_assistant",
                        lambda: HomeAssistantClient(base_url="", token=""))
    res = ha_action.home_assistant({"action": "status"})
    assert res.status == "failed"
    assert "not configured" in res.summary


def test_status_reachable(fake):
    res = ha_action.home_assistant({"action": "status"})
    assert res.status == "success"
    assert "reachable" in res.summary


def test_entities_domain_filter(fake):
    res = ha_action.home_assistant({"action": "entities", "domain": "light"})
    assert res.status == "success"
    assert res.data["count"] == 1
    assert res.data["entities"][0]["entity_id"] == "light.kitchen"


def test_get_state(fake):
    res = ha_action.home_assistant({"action": "get_state", "entity_id": "light.kitchen"})
    assert res.status == "success"
    assert res.data["state"] == "on"


def test_turn_on_dispatches_service(fake):
    res = ha_action.home_assistant({"action": "turn_on", "entity_id": "light.kitchen"})
    assert res.status == "success"
    method, path, payload = fake.calls[-1]
    assert method == "POST"
    assert path == "/api/services/light/turn_on"
    assert payload["entity_id"] == "light.kitchen"


def test_service_allowlist_rejects_scripts(fake):
    res = ha_action.home_assistant(
        {"action": "call", "entity_id": "script.evil", "domain": "script", "service": "evil"})
    assert res.status == "failed"
    assert "not allowlisted" in res.summary
    # Nothing was dispatched.
    assert all(not c[1].startswith("/api/services/") for c in fake.calls)


def test_unknown_action_fails(fake):
    res = ha_action.home_assistant({"action": "explode"})
    assert res.status == "failed"
