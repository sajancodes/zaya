"""Tests for Smart Home IoT Bridge, Tuya Cloud OpenAPI Client, and Smart Home Action.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from actions.smart_home import smart_home
from core.execution_policy import TRUST_EXTERNAL_MESSAGE, with_trust
from core.iot_bridge import IoTBridge
from core.tools.routing import ToolRouter
from core.tuya_cloud import TuyaCloudClient, TuyaConfig, load_tuya_config, save_tuya_config


@pytest.fixture
def temp_iot_bridge():
    with tempfile.TemporaryDirectory() as td:
        storage_path = Path(td) / "test_iot_devices.json"
        # Use an unconfigured Tuya client so local/simulated tests stay isolated from real config
        tuya = TuyaCloudClient(config=TuyaConfig())
        bridge = IoTBridge(storage_path=storage_path, tuya_client=tuya)
        yield bridge


def test_device_registration_and_listing(temp_iot_bridge):
    bridge = temp_iot_bridge
    bridge.register_device("light.desk_lamp", name="Desk Lamp", domain="light")
    bridge.register_device("switch.fan", name="Ceiling Fan", domain="switch")

    all_devs = bridge.list_devices()
    assert len(all_devs) == 2

    lights = bridge.list_devices(domain="light")
    assert len(lights) == 1
    assert lights[0].entity_id == "light.desk_lamp"


def test_device_control_lifecycle(temp_iot_bridge):
    bridge = temp_iot_bridge
    bridge.register_device("light.study", name="Study Light", domain="light", initial_state="off")

    # Turn on
    res = bridge.control_device("light.study", action="turn_on", attributes={"brightness": 80})
    assert res["state"] == "on"
    assert res["attributes"]["brightness"] == 80

    # Toggle
    res_toggle = bridge.control_device("light.study", action="toggle")
    assert res_toggle["state"] == "off"

    # Turn off
    res_off = bridge.control_device("light.study", action="turn_off")
    assert res_off["state"] == "off"


def test_storage_persistence(temp_iot_bridge):
    bridge = temp_iot_bridge
    bridge.register_device(
        "climate.thermostat",
        name="Thermostat",
        domain="climate",
        initial_state="idle",
        attributes={"temperature": 21.5},
    )

    # New bridge instance reading same file
    bridge2 = IoTBridge(storage_path=bridge.storage_path, tuya_client=TuyaCloudClient(config=TuyaConfig()))
    dev = bridge2.get_device("climate.thermostat")
    assert dev is not None
    assert dev.name == "Thermostat"
    assert dev.attributes["temperature"] == 21.5


def test_smart_home_action_handler(temp_iot_bridge, monkeypatch):
    monkeypatch.setattr("actions.smart_home.get_iot_bridge", lambda: temp_iot_bridge)

    # Register
    reg_res = smart_home({
        "action": "register",
        "entity_id": "light.living_room",
        "name": "Living Room Ceiling Light",
        "domain": "light",
    })
    assert reg_res.status == "success"

    # Turn on
    on_res = smart_home({
        "action": "turn_on",
        "entity_id": "light.living_room",
        "brightness": 100,
    })
    assert on_res.status == "success"
    assert on_res.data["state"] == "on"
    assert on_res.data["attributes"]["brightness"] == 100

    # List
    list_res = smart_home({"action": "list"})
    assert list_res.status == "success"
    assert len(list_res.data["devices"]) == 1

    # Unauthorized access check
    with with_trust(TRUST_EXTERNAL_MESSAGE):
        with pytest.raises(PermissionError):
            smart_home({"action": "list"})


def test_tuya_signing_and_token_refresh(monkeypatch):
    cfg = TuyaConfig(client_id="cid123", client_secret="sec456", region="in", uid="uid789")
    client = TuyaCloudClient(config=cfg)

    headers = client._build_signed_headers(
        method="GET",
        path_with_query="/v1.0/token?grant_type=1",
        body_bytes=b"",
        access_token="",
        timestamp_ms="1700000000000",
    )
    empty_sha = hashlib.sha256(b"").hexdigest()
    expected_str = f"cid1231700000000000GET\n{empty_sha}\n\n/v1.0/token?grant_type=1"
    expected_sig = hmac.new(b"sec456", expected_str.encode("utf-8"), hashlib.sha256).hexdigest().upper()
    assert headers["sign"] == expected_sig
    assert headers["sign_method"] == "HMAC-SHA256"
    assert headers["client_id"] == "cid123"

    # Verify automatic retry on expired token (code 1010) using pooled HTTPSConnection
    calls = []

    class FakeHTTPSConnection:
        def __init__(self, host, port=None, timeout=6.0):
            self.host = host
            self._last_path = ""
            self._last_headers = {}

        def request(self, method, path, body=None, headers=None):
            self._last_path = path
            self._last_headers = headers or {}
            calls.append(path)

        def getresponse(self):
            resp = MagicMock()
            resp.status = 200
            if "/v1.0/token" in self._last_path:
                tok = "tok_new" if len(calls) > 2 else "tok_old"
                payload = {"success": True, "result": {"access_token": tok, "expire_time": 7200, "uid": "uid789"}}
            elif self._last_headers.get("access_token") == "tok_old":
                payload = {"success": False, "code": 1010, "msg": "token invalid"}
            else:
                payload = {"success": True, "result": True}
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            return resp

        def close(self):
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", FakeHTTPSConnection)
    ok = client.send_commands("dev001", [{"code": "switch_1", "value": True}])
    assert ok is True
    assert len(calls) == 4  # token(old) -> cmd(1010) -> token(new) -> cmd(ok)


def test_tuya_sync_and_control_via_bridge(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        storage_path = Path(td) / "iot_devices.json"
        cfg = TuyaConfig(client_id="cid", client_secret="sec", region="in", uid="u1")
        client = TuyaCloudClient(config=cfg)

        monkeypatch.setattr(client, "list_devices", lambda: [
            {
                "id": "tuya_sw_01",
                "name": "Bedroom Light Switch",
                "category": "kg",
                "online": True,
                "status": [
                    {"code": "switch_1", "value": False},
                    {"code": "switch_2", "value": True},
                ],
            },
            {
                "id": "tuya_bulb_01",
                "name": "Desk Bulb",
                "category": "dj",
                "online": True,
                "status": [
                    {"code": "switch_led", "value": False},
                    {"code": "bright_value_v2", "value": 500},
                ],
            },
        ])

        sent_commands = []
        monkeypatch.setattr(
            client,
            "send_commands",
            lambda dev_id, cmds: sent_commands.append((dev_id, cmds)) or True,
        )

        bridge = IoTBridge(storage_path=storage_path, tuya_client=client)
        synced = bridge.sync_tuya_devices()
        assert len(synced) == 2

        # Friendly name control + multi-gang channel 2
        res = bridge.control_device("Bedroom Light Switch", action="turn_on", attributes={"channel": 2})
        assert res["tuya_dispatched"] is True
        assert res["state"] == "on"
        assert sent_commands[-1] == ("tuya_sw_01", [{"code": "switch_2", "value": True}])

        # Dimmer bulb control with brightness scaling (0-100 -> 10-1000)
        res_bulb = bridge.control_device("Desk Bulb", action="turn_on", attributes={"brightness": 75})
        assert res_bulb["tuya_dispatched"] is True
        assert sent_commands[-1] == (
            "tuya_bulb_01",
            [{"code": "switch_led", "value": True}, {"code": "bright_value_v2", "value": 750}],
        )


def test_smart_home_configure_and_sync_actions(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        cfg_path = td_path / "api_keys.json"
        cfg_path.write_text(json.dumps({"gemini_api_key": "keep_me"}), encoding="utf-8")
        storage_path = td_path / "iot_devices.json"

        # Redirect config path for save/load
        monkeypatch.setattr("core.tuya_cloud._CONFIG_PATH", cfg_path)

        client = TuyaCloudClient(config=TuyaConfig())
        monkeypatch.setattr(client, "list_devices", lambda: [
            {
                "id": "sw_hall",
                "name": "Hallway Switch",
                "category": "kg",
                "online": True,
                "status": [{"code": "switch_1", "value": False}],
            }
        ])
        monkeypatch.setattr(client, "send_commands", lambda dev_id, cmds: True)

        bridge = IoTBridge(storage_path=storage_path, tuya_client=client)
        monkeypatch.setattr("actions.smart_home.get_iot_bridge", lambda: bridge)

        res = smart_home({
            "action": "configure_tuya",
            "client_id": "my_cid",
            "client_secret": "my_sec",
            "region": "in",
            "uid": "my_uid",
        })
        assert res.status == "success"
        assert res.data["synced_count"] == 1

        # Existing keys in api_keys.json must be preserved
        saved_json = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved_json["gemini_api_key"] == "keep_me"
        loaded = load_tuya_config(cfg_path)
        assert loaded.client_id == "my_cid"
        assert loaded.region == "in"

        # Turn on by friendly name via smart_home action
        on_res = smart_home({"action": "turn_on", "entity_id": "Hallway Switch"})
        assert on_res.status == "success"
        assert on_res.data["tuya_dispatched"] is True


def test_tool_router_routes_lights_to_smart_home():
    router = ToolRouter()
    decls = [
        {"name": "smart_home", "description": "Control smart home lights and switches.", "parameters": {}},
        {"name": "open_app", "description": "Open an application.", "parameters": {}},
    ]
    result = router.route("turn on my bedroom smart light switch", decls)
    names = [d["name"] for d in result.declarations]
    assert "smart_home" in names


def test_channel_aliases_resolution_and_action(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        storage_path = Path(td) / "iot_devices.json"
        client = TuyaCloudClient(config=TuyaConfig(client_id="cid", client_secret="sec", region="eu"))
        sent_commands = []
        monkeypatch.setattr(client, "list_devices", lambda: [
            {
                "id": "bff_4ch",
                "name": "Wi-Fi 4CH Switch",
                "category": "kg",
                "online": True,
                "status": [
                    {"code": "switch_1", "value": False},
                    {"code": "switch_2", "value": False},
                    {"code": "switch_3", "value": False},
                    {"code": "switch_4", "value": True},
                ],
            }
        ])
        monkeypatch.setattr(
            client,
            "send_commands",
            lambda dev_id, cmds: sent_commands.append((dev_id, cmds)) or True,
        )

        bridge = IoTBridge(storage_path=storage_path, tuya_client=client)
        bridge.sync_tuya_devices()
        monkeypatch.setattr("actions.smart_home.get_iot_bridge", lambda: bridge)

        alias_res = smart_home({
            "action": "set_aliases",
            "entity_id": "switch.wi_fi_4ch_switch",
            "channel_aliases": {
                "1": "lights",
                "2": "fan",
                "3": "nothing",
                "4": "wifi/internet",
            },
        })
        assert alias_res.status == "success"

        # Control by appliance name ("fan" -> switch_2, "wifi" -> switch_4, "lights" -> switch_1)
        fan_res = smart_home({"action": "turn_on", "entity_id": "fan"})
        assert fan_res.status == "success"
        assert fan_res.data["channel"] == 2
        assert fan_res.data["channel_label"] == "fan"
        assert sent_commands[-1] == ("bff_4ch", [{"code": "switch_2", "value": True}])

        wifi_res = smart_home({"action": "turn_off", "entity_id": "wifi"})
        assert wifi_res.status == "success"
        assert wifi_res.data["channel"] == 4
        assert sent_commands[-1] == ("bff_4ch", [{"code": "switch_4", "value": False}])

        light_res = smart_home({"action": "turn_on", "entity_id": "light"})
        assert light_res.status == "success"
        assert light_res.data["channel"] == 1
        assert sent_commands[-1] == ("bff_4ch", [{"code": "switch_1", "value": True}])


def test_fast_reflex_smart_home_sub_millisecond(monkeypatch, tmp_path):
    import threading
    import time
    from core.fast_reflex import fast_reflex

    # tmp_path is cleaned up after the async dispatch threads have finished;
    # TemporaryDirectory here raced with those threads on Windows.
    storage_path = tmp_path / "iot_devices.json"
    client = TuyaCloudClient(config=TuyaConfig(client_id="cid", client_secret="sec", region="eu"))
    dispatched = threading.Event()
    sent_commands = []

    monkeypatch.setattr(client, "list_devices", lambda: [
        {
            "id": "bff_4ch",
            "name": "Wi-Fi 4CH Switch",
            "category": "kg",
            "online": True,
            "status": [
                {"code": "switch_1", "value": False},
                {"code": "switch_2", "value": False},
                {"code": "switch_3", "value": False},
                {"code": "switch_4", "value": True},
            ],
        }
    ])

    def fake_send(dev_id, cmds):
        sent_commands.append((dev_id, cmds))
        dispatched.set()
        return True

    monkeypatch.setattr(client, "send_commands", fake_send)

    bridge = IoTBridge(storage_path=storage_path, tuya_client=client)
    bridge.sync_tuya_devices()
    bridge.set_channel_aliases("switch.wi_fi_4ch_switch", {
        "1": "lights",
        "2": "fan",
        "3": "nothing",
        "4": "wifi/internet",
    })
    monkeypatch.setattr("core.iot_bridge.get_iot_bridge", lambda: bridge)

    # Questions must not trigger action reflex
    assert fast_reflex.handle("are the lights on?") is None

    t0 = time.perf_counter()
    res = fast_reflex.handle("lights on")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert res is not None
    assert res.matched is True
    assert res.intent == "SMART_HOME_CONTROL"
    assert res.data["channel"] == 1
    assert res.data["async_dispatched"] is True
    assert elapsed_ms < 10.0  # Sub-ms in steady state; generous CI bound
    assert dispatched.wait(timeout=1.0)
    assert sent_commands[-1] == ("bff_4ch", [{"code": "switch_1", "value": True}])

    res_fan = fast_reflex.handle("turn off the fan")
    assert res_fan is not None and res_fan.data["channel"] == 2 and res_fan.data["requested_state"] == "off"

    res_ch4 = fast_reflex.handle("switch 4 off")
    assert res_ch4 is not None and res_ch4.data["channel"] == 4 and res_ch4.data["requested_state"] == "off"



def test_failed_network_control_preserves_last_confirmed_state(temp_iot_bridge, monkeypatch):
    bridge = temp_iot_bridge
    bridge.register_device("switch.lab", initial_state="off", attributes={"tuya_device_id": "fixture-device"})
    monkeypatch.setattr(bridge, "_dispatch_tuya_local_control", lambda *_: False)

    result = bridge.control_device("switch.lab", action="turn_on")

    assert not result["success"]
    assert result["state"] == "off"
    assert result["requested_state"] == "on"
    assert bridge.get_device("switch.lab").state == "off"
