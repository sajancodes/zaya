import json
import tempfile
from pathlib import Path
import pytest

from tools.prepare_android_release import (
    EXPECTED_SIGNER_SHA256,
    extract_apk_manifest_versions,
    extract_apk_v2_signing_cert_sha256,
    prepare,
)


def test_android_release_apk_signer_matches_production():
    apk_path = Path("dist/android-release/Zaya-Companion.apk")
    if not apk_path.exists():
        pytest.skip("dist/android-release/Zaya-Companion.apk not found")

    fingerprint = extract_apk_v2_signing_cert_sha256(apk_path)
    assert fingerprint is not None
    assert fingerprint == EXPECTED_SIGNER_SHA256


def test_prepare_android_release_rejects_mismatched_signer(tmp_path: Path):
    apk_path = Path("dist/android-release/Zaya-Companion.apk")
    if not apk_path.exists():
        pytest.skip("dist/android-release/Zaya-Companion.apk not found")

    apk_code, apk_name = extract_apk_manifest_versions(apk_path)
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps({
        "elements": [{"versionCode": apk_code, "versionName": apk_name}]
    }), encoding="utf-8")

    out_dir = tmp_path / "out"

    # Expecting a different signer must raise ValueError
    with pytest.raises(ValueError, match="signing certificate mismatch"):
        prepare(
            apk=apk_path,
            metadata=metadata,
            destination=out_dir,
            expected_signer="0000000000000000000000000000000000000000000000000000000000000000",
        )


def test_prepare_android_release_success(tmp_path: Path):
    apk_path = Path("dist/android-release/Zaya-Companion.apk")
    if not apk_path.exists():
        pytest.skip("dist/android-release/Zaya-Companion.apk not found")

    apk_code, apk_name = extract_apk_manifest_versions(apk_path)
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps({
        "elements": [{"versionCode": apk_code, "versionName": apk_name}]
    }), encoding="utf-8")

    out_dir = tmp_path / "out"
    manifest = prepare(
        apk=apk_path,
        metadata=metadata,
        destination=out_dir,
        expected_signer=EXPECTED_SIGNER_SHA256,
    )

    assert manifest["version_code"] == apk_code
    assert manifest["version_name"] == apk_name
    assert (out_dir / "update.json").exists()
    assert (out_dir / "Zaya-Companion.apk").exists()
    assert (out_dir / "notes.md").exists()



def test_release_packaging_rejects_unsigned_archive(tmp_path, monkeypatch):
    from zipfile import ZipFile

    apk = tmp_path / "unsigned.apk"
    with ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", "<manifest/>")
    metadata = tmp_path / "meta.json"
    metadata.write_text(json.dumps({"elements": [{"versionCode": 1, "versionName": "fixture"}]}))
    monkeypatch.setattr("tools.prepare_android_release.extract_apk_manifest_versions", lambda path: (1, "fixture"))
    sdk = tmp_path / "sdk"
    signer = sdk / "build-tools" / "36.0.0" / "lib" / "apksigner.jar"
    signer.parent.mkdir(parents=True)
    signer.touch()
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    calls = []

    def reject(command, **kwargs):
        from subprocess import CompletedProcess
        calls.append(command)
        return CompletedProcess(command, 1, stdout="", stderr="DOES NOT VERIFY")

    monkeypatch.setattr("tools.prepare_android_release.subprocess.run", reject)
    output = tmp_path / "release"
    with pytest.raises(ValueError, match="signature verification failed"):
        prepare(apk, metadata, output, expected_signer=EXPECTED_SIGNER_SHA256)
    assert calls[0][-3:] == ["verify", "--print-certs", str(apk.resolve())]
    assert not output.exists()
