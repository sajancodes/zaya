"""Tests for Tuya LAN (local protocol) control and bridge integration.
Created and developed by Sajan Rai for Zaya.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from actions.smart_home import smart_home
from core.iot_bridge import IoTBridge
from core.tuya_cloud import TuyaCloudClient, TuyaConfig
from core.tuya_local import (
    TuyaLocalClient,
    TuyaLocalDeviceConfig,
    dp_code_to_index,
    import_from_tinytuya_json,
    load_tuya_local_config,
    save_tuya_local_config,
)


LOCAL_CFG = {
    "tuya_sw_01": {
        "local_key": "local_secret_123",
        "address": "192.168.1.50",
        "version": 3.3,
        "name": "Wi-Fi 4CH Switch",
        "dp_codes": {
            "1": "switch_1",
            "2": "switch_2",
            "3": "switch_3",
            "4": "switch_4",
        },
    }
}


class FakeDevice:
    """Minimal stand-in for tinytuya.Device with observable calls."""

    def __init__(self, device_id, address, local_key, version):
        self.device_id = device_id
        self.address = address
        self.local_key = local_key
        self.version = version
        self.persistent = False
        self.calls: list[tuple[int, object]] = []
        self.fail = False

    def set_socketPersistent(self, enabled):
        self.persistent = bool(enabled)

    def status(self):
        return {"dps": {"1": True, "2": False, "4": True}}

    def set_value(self, index, value):
        if self.fail:
            raise RuntimeError("lan unreachable")
        self.calls.append((int(index), value))
        return True


class FakeTinytuyaModule:
    def __init__(self):
        self.devices: list[FakeDevice] = []

    def Device(self, device_id, address, local_key, version):  # noqa: N802 - matches tinytuya
        dev = FakeDevice(device_id, address, local_key, version)
        self.devices.append(dev)
        return dev


@pytest.fixture
def fake_module():
    return FakeTinytuyaModule()


@pytest.fixture
def local_configs():
    return load_tuya_local_config(config_path=None, data={
        "tuya": {"region": "eu"},
        "tuya_local": LOCAL_CFG,
    })


def test_config_loading_preserves_other_keys_and_redacts_secret():
    cfg = TuyaLocalDeviceConfig(
        device_id="dev1",
        local_key="super_secret",
        address="192.168.1.9",
        version=3.4,
        dp_codes={"1": "switch_led", "2": "bright_value_v2"},
    )
    assert cfg.is_configured
    assert "super_secret" not in repr(cfg)
    assert "super_secret" not in str(cfg)
    assert dp_code_to_index("switch_led", cfg) == 1
    assert dp_code_to_index("bright_value_v2", cfg) == 2
    assert dp_code_to_index("switch_3", cfg) == 3
    assert dp_code_to_index("switch_led_renamed", cfg) is None


def test_env_override_for_single_device(monkeypatch):
    monkeypatch.setenv("TUYA_LOCAL_DEVICE_ID", "env_device")
    monkeypatch.setenv("TUYA_LOCAL_KEY", "env_key")
    monkeypatch.setenv("TUYA_LOCAL_ADDRESS", "10.0.0.7")
    monkeypatch.setenv("TUYA_LOCAL_VERSION", "3.4")
    configs = load_tuya_local_config(config_path=None, data={})
    assert "env_device" in configs
    assert configs["env_device"].local_key == "env_key"
    assert configs["env_device"].version == 3.4


def test_save_and_import_preserve_existing_config(tmp_path):
    path = tmp_path / "api_keys.json"
    path.write_text(json.dumps({"gemini_api_key": "keep_me", "tuya": {"region": "eu"}}), encoding="utf-8")

    save_tuya_local_config({"dev1": {
        "local_key": "key1",
        "address": "192.168.1.5",
        "version": 3.3,
    }}, config_path=path)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["gemini_api_key"] == "keep_me"
    assert saved["tuya"]["region"] == "eu"
    assert saved["tuya_local"]["dev1"]["local_key"] == "key1"

    wizard = {"devices": [{
        "id": "dev2",
        "key": "key2",
        "ip": "192.168.1.6",
        "version": 3.4,
        "name": "Bulb",
        "mapping": {
            "1": {"code": "switch_led", "type": "bool"},
            "2": {"code": "bright_value_v2", "type": "integer"},
        },
    }]}
    wizard_path = tmp_path / "devices.json"
    wizard_path.write_text(json.dumps(wizard), encoding="utf-8")
    imported = import_from_tinytuya_json(wizard_path)
    assert imported["dev2"]["local_key"] == "key2"
    assert imported["dev2"]["address"] == "192.168.1.6"
    assert imported["dev2"]["dp_codes"] == {"1": "switch_led", "2": "bright_value_v2"}


def test_client_status_and_command_round_trip(local_configs, fake_module):
    client = TuyaLocalClient(configs=local_configs, tinytuya_module=fake_module)
    assert client.configured_ids() == {"tuya_sw_01"}
    assert client.is_configured("tuya_sw_01")

    status = client.get_status("tuya_sw_01")
    assert {"code": "switch_1", "value": True} in status
    assert {"code": "switch_4", "value": True} in status

    ok = client.send_commands("tuya_sw_01", [{"code": "switch_2", "value": True}])
    assert ok is True
    assert fake_module.devices[0].calls == [(2, True)]
    assert fake_module.devices[0].persistent is True


def test_client_failure_returns_false_and_invalidates_cache(local_configs, fake_module):
    client = TuyaLocalClient(configs=local_configs, tinytuya_module=fake_module)
    assert client.send_commands("tuya_sw_01", [{"code": "switch_1", "value": True}]) is True
    fake_module.devices[0].fail = True
    assert client.send_commands("tuya_sw_01", [{"code": "switch_1", "value": False}]) is False
    # A fresh session is created after the failed one was discarded.
    assert client.send_commands("tuya_sw_01", [{"code": "switch_1", "value": True}]) is True
    assert len(fake_module.devices) == 2


def _make_bridge(tmp_path, local_client, cloud_configured=True):
    cloud = TuyaCloudClient(config=TuyaConfig(
        client_id="cid" if cloud_configured else "",
        client_secret="sec" if cloud_configured else "",
    ))
    cloud_calls: list[tuple[str, list]] = []
    cloud.send_commands = lambda dev_id, cmds: cloud_calls.append((dev_id, cmds)) or True
    bridge = IoTBridge(
        storage_path=tmp_path / "iot_devices.json",
        tuya_client=cloud,
        tuya_local_client=local_client,
    )
    bridge.register_device(
        "switch.local",
        name="Local Switch",
        domain="switch",
        attributes={
            "provider": "tuya",
            "tuya_device_id": "tuya_sw_01",
            "tuya_dp_code": "switch_1",
            "tuya_dps": {"switch_1": False, "switch_2": True},
        },
    )
    return bridge, cloud_calls


def test_bridge_uses_lan_first_and_skips_cloud(tmp_path):
    local = MagicMock()
    local.configured_ids.return_value = {"tuya_sw_01"}
    local.is_configured.return_value = True
    local.send_commands.return_value = True
    bridge, cloud_calls = _make_bridge(tmp_path, local)

    res = bridge.control_device("switch.local", action="turn_on", attributes={"channel": 2})

    assert res["local_dispatched"] is True
    assert res["tuya_dispatched"] is False
    assert res["state"] == "on"
    assert cloud_calls == []
    args, kwargs = local.send_commands.call_args
    assert args[0] == "tuya_sw_01"
    assert args[1] == [{"code": "switch_2", "value": True}]
    assert kwargs["dp_map"] == {"switch_1": False, "switch_2": True}


def test_bridge_falls_back_to_cloud_when_lan_fails(tmp_path):
    local = MagicMock()
    local.configured_ids.return_value = {"tuya_sw_01"}
    local.is_configured.return_value = True
    local.send_commands.return_value = False
    bridge, cloud_calls = _make_bridge(tmp_path, local)

    res = bridge.control_device("switch.local", action="turn_off", attributes={"channel": 1})

    assert res["local_dispatched"] is False
    assert res["tuya_dispatched"] is True
    assert cloud_calls == [("tuya_sw_01", [{"code": "switch_1", "value": False}])]


def test_bridge_refresh_prefers_lan_status(tmp_path):
    local = MagicMock()
    local.configured_ids.return_value = {"tuya_sw_01"}
    local.is_configured.return_value = True
    local.get_status.return_value = [{"code": "switch_1", "value": True}]
    bridge, _ = _make_bridge(tmp_path, local)

    refreshed = bridge.refresh_device_status("switch.local")
    assert refreshed["state"] == "on"
    assert refreshed["attributes"]["tuya_dps"]["switch_1"] is True


def test_sync_local_devices_registers_configured_devices(tmp_path):
    local = MagicMock()
    local.configured_ids.return_value = {"tuya_sw_01"}
    local.is_configured.return_value = True
    local.get_status.return_value = [{"code": "switch_1", "value": True}]
    local.get_config.return_value = TuyaLocalDeviceConfig(
        device_id="tuya_sw_01",
        local_key="secret",
        address="192.168.1.50",
        version=3.3,
        name="Wi-Fi 4CH Switch",
    )
    bridge = IoTBridge(
        storage_path=tmp_path / "lan_devices.json",
        tuya_client=TuyaCloudClient(config=TuyaConfig()),
        tuya_local_client=local,
    )
    bridge.register_device(
        "switch.wi_fi_4ch_switch",
        name="Old Name",
        domain="switch",
        attributes={"tuya_device_id": "tuya_sw_01", "channel_aliases": {"1": "light", "2": "fan"}},
    )

    devices = bridge.sync_local_devices()
    assert len(devices) == 1
    assert devices[0].entity_id == "switch.wi_fi_4ch_switch"
    assert devices[0].attributes["local_available"] is True
    assert devices[0].attributes["channel_aliases"] == {"1": "light", "2": "fan"}
    assert devices[0].state == "on"
    assert "secret" not in json.dumps([dev.__dict__ for dev in devices])


def test_action_reports_lan_evidence_and_syncs_without_cloud(tmp_path, monkeypatch):
    local = MagicMock()
    local.configured_ids.return_value = {"tuya_sw_01"}
    local.is_configured.return_value = True
    local.send_commands.return_value = True
    local.get_status.return_value = [{"code": "switch_1", "value": False}]
    local.get_config.return_value = TuyaLocalDeviceConfig("tuya_sw_01", "secret", "192.168.1.50")
    bridge, _ = _make_bridge(tmp_path, local, cloud_configured=False)
    monkeypatch.setattr("actions.smart_home.get_iot_bridge", lambda: bridge)

    res = smart_home({"action": "turn_on", "entity_id": "switch.local", "channel": 1})
    assert res.status == "success"
    assert res.evidence[0]["source"] == "tuya_local"

    synced = smart_home({"action": "sync"})
    assert synced.status == "success"
    assert synced.evidence[0]["source"] == "tuya_local"
