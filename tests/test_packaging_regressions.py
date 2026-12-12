"""Packaging regressions: frozen mutable-path redirect, fail-closed Windows
preparer, setup.py core-failure exit, telegram TTS rewire."""
import importlib.util
import io
import sys
import wave
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_mutable_path_frozen_redirects_even_when_writable(tmp_path, monkeypatch):
    from core import runtime_paths as rp

    resource = tmp_path / "res"
    appdata = tmp_path / "appdata"
    (resource / "memory").mkdir(parents=True)
    monkeypatch.setattr(rp, "is_frozen", lambda: True)
    monkeypatch.setattr(rp, "get_resource_dir", lambda: resource)
    monkeypatch.setattr(rp, "get_app_root", lambda: resource)
    monkeypatch.setenv("ZAYA_USER_DATA_DIR", str(appdata))
    monkeypatch.delenv("ZAYA_FORCE_APPDATA", raising=False)

    legacy = resource / "memory" / "reminders.db"
    assert rp.mutable_path(legacy) == appdata / "memory" / "reminders.db"
    assert rp.mutable_path(resource / "zayabar.json") == appdata / "zayabar.json"
    # Non-mutable locations stay put.
    assert rp.mutable_path(resource / "assets" / "x.png") == resource / "assets" / "x.png"


def test_prepare_windows_release_requires_hand_worker(tmp_path):
    prep = _load("prepare_windows_release_under_test", REPO / "tools" / "prepare_windows_release.py")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "Zaya.exe").write_bytes(b"fake")
    with pytest.raises(FileNotFoundError, match="hand worker"):
        prep.prepare_windows_release(app_dir, tmp_path / "out", "0.5.1", 10008)


def test_setup_exits_nonzero_when_core_install_fails(monkeypatch):
    setup = _load("zaya_setup_under_test", REPO / "setup.py")
    monkeypatch.setattr(setup, "_install_core_requirements", lambda: False)
    monkeypatch.setattr(setup, "_ensure_directories", lambda: None)
    monkeypatch.setattr(setup, "_check_assets", lambda: None)
    monkeypatch.setattr(sys, "argv", ["setup.py", "--skip-browsers"])
    with pytest.raises(SystemExit) as exc:
        setup.main()
    assert exc.value.code == 1


def test_telegram_synthesize_uses_current_piper_interface(monkeypatch):
    ops = _load("telegram_ops_under_test", REPO / "plugins" / "_telegram_ops.py")
    from core.providers.speech.base import AudioChunk

    class _StubTTS:
        def synthesize(self, text, *, language="", voice=""):
            return AudioChunk(b"\x01\x00" * 12000, 24000)  # 1s of PCM

    monkeypatch.setattr(ops, "_build", lambda pid: _StubTTS())
    monkeypatch.setattr(ops, "tts_ready", lambda: (True, "system_tts"))
    result = ops.synthesize("hello")
    assert result["kind"] in ("voice", "audio")
    assert result["seconds"] >= 1
    if result["kind"] == "audio":
        with wave.open(io.BytesIO(result["data"])) as wav:
            assert wav.getframerate() == 24000
            assert wav.getnframes() == 12000
