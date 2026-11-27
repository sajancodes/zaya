"""Zaya — created by Sajan Rai — helper for Tuya LAN (local protocol) setup.

Imports the device list produced by ``tinytuya wizard`` into the gitignored
``config/api_keys.json`` and prints configured devices without exposing local
keys.

Usage (from the Zaya root):

    python tools/setup_tuya_local.py --wizard-json devices.json
    python tools/setup_tuya_local.py --list
    python tools/setup_tuya_local.py --scan
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.tuya_local import (  # noqa: E402
    _CONFIG_PATH,
    import_from_tinytuya_json,
    load_tuya_local_config,
    save_tuya_local_config,
)


def _print_configs(config_path: Path) -> None:
    configs = load_tuya_local_config(config_path=config_path)
    if not configs:
        print("No tuya_local devices configured.")
        return
    print(f"LAN devices in {config_path}:")
    for device_id, cfg in configs.items():
        dp_codes = cfg.dp_codes or {}
        print(
            f"  {device_id} | name={cfg.name or '-'} | address={cfg.address or 'auto/broadcast'} "
            f"| version={cfg.version} | configured={cfg.is_configured} | dp_codes={dp_codes}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Tuya LAN devices for Zaya.")
    parser.add_argument("--config", type=Path, default=_CONFIG_PATH, help="api_keys.json path")
    parser.add_argument("--wizard-json", type=Path, help="devices.json from tinytuya wizard to import")
    parser.add_argument("--list", action="store_true", help="list configured LAN devices")
    parser.add_argument("--scan", action="store_true", help="scan the LAN with tinytuya (read-only)")
    args = parser.parse_args()

    if args.wizard_json:
        try:
            entries = import_from_tinytuya_json(args.wizard_json)
        except (OSError, ValueError) as exc:
            print(f"Could not read wizard output: {exc}")
            return 1
        if not entries:
            print("No devices found in the wizard output.")
            return 1
        save_tuya_local_config(entries, config_path=args.config)
        print(f"Saved {len(entries)} LAN device(s) to {args.config} (local keys hidden).")

    if args.scan:
        try:
            import tinytuya  # type: ignore
        except ImportError:
            print("tinytuya is not installed in this interpreter.")
            return 1
        try:
            found = tinytuya.scan() or []
        except Exception as exc:
            print(f"LAN scan failed: {exc}")
            return 1
        print(f"Found {len(found)} Tuya device(s) on the LAN:")
        for dev in found:
            if isinstance(dev, dict):
                print(
                    f"  {dev.get('id', '?')} | ip={dev.get('ip', '?')} "
                    f"| version={dev.get('version', '?')}"
                )

    _print_configs(args.config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
