# Tuya LAN (local) control setup

Zaya now controls Tuya/Smart Life devices over the LAN first and falls back to Tuya Cloud.
Expected physical latency drops from ~100–350 ms (cloud) to ~10–50 ms on the LAN.

## 1. Prerequisites

- Device and PC on the **same subnet/VLAN** (no guest-network/client isolation).
- Firewall allows **UDP 6666/6667** (discovery) and **TCP 6668** (control).
- `tinytuya` is already installed in the Zaya venv (`tinytuya.exe`).
- You need the device's **local key** from the Tuya IoT project that owns the switch.

## 2. Get the local key with the tinytuya wizard

```bat
.venv\Scripts\python.exe -m tinytuya wizard
```

Use the same Access ID/Secret as your configured Tuya Cloud project (`config/api_keys.json` → `tuya`).
If asked for an app UID, open Tuya IoT Platform → your project → **Devices → Link App Account** and add
that UID to the `tuya` block. The wizard writes `tinytuya.json` containing device IDs, keys, IPs and
protocol versions.

> Re-pairing or factory-resetting the device changes its local key. Re-run the wizard in that case.

## 3. Import the wizard output

```bat
.venv\Scripts\python.exe tools/setup_tuya_local.py --wizard-json tinytuya.json
.venv\Scripts\python.exe tools/setup_tuya_local.py --list
```

The script merges devices into the gitignored `config/api_keys.json` under `tuya_local` and never
prints local keys. Resulting shape:

```json
"tuya_local": {
  "<device_id>": {
    "local_key": "...",
    "address": "192.168.1.50",
    "version": 3.3,
    "name": "Wi-Fi 4CH Switch",
    "dp_codes": {"1": "switch_1", "2": "switch_2", "3": "switch_3", "4": "switch_4"}
  }
}
```

`dp_codes` maps numeric Data Point indexes to their code names. For plain multi-gang switches the
`switch_N` convention is inferred automatically, so you can omit it. For dimmable bulbs, set it
explicitly, e.g. `{"1": "switch_led", "2": "bright_value_v2"}` — brightness commands need the real
code.

A single device can alternatively be configured via environment variables:
`TUYA_LOCAL_DEVICE_ID`, `TUYA_LOCAL_KEY`, `TUYA_LOCAL_ADDRESS`, `TUYA_LOCAL_VERSION`,
`TUYA_LOCAL_DP_CODES` (JSON object).

## 4. Restart Zaya

At startup `get_iot_bridge()` registers LAN-configured devices automatically. You can also ask
Zaya to sync, or run from the repo root:

```bat
.venv\Scripts\python.exe -m pytest tests/test_tuya_local.py tests/test_smart_home.py -q
```

Try: **"lights on"**, **"turn off the fan"**, **"switch 4 off"**. The ack is immediate; the LAN
command follows on a background thread. If LAN fails, Tuya Cloud is used automatically.

## 5. Status and troubleshooting

```bat
.venv\Scripts\python.exe tools/setup_tuya_local.py --scan
```

- Command reported as `tuya_cloud` instead of `tuya_local` → LAN call failed; check firewall,
  subnet, local key and protocol version. Cloud fallback is working as designed.
- `device is on` but nothing happens → wrong `version` (try 3.3 vs 3.4/3.5) or stale local key.
- Dimmer does not respond → add the correct `dp_codes` mapping.
- Local keys are secrets: `config/api_keys.json` is gitignored. Do not commit or share it.
