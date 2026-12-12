"""Package a signed APK, optional Play Store AAB, and bounded metadata for the public update channel."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import zipfile
from pathlib import Path

# Production Companion signing certificate fingerprint (matches existing public releases)
EXPECTED_SIGNER_SHA256 = "b54d592e8e1e7da30cc07a6937cb9a399e012dbfc0aa7634d2fd19248c86a8e2"


def verify_apk_signing_certificate(apk: Path, expected_signer: str) -> None:
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not sdk and os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        sdk = str(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    candidates = []
    if sdk:
        for jar in (Path(sdk) / "build-tools").glob("*/lib/apksigner.jar"):
            version = jar.parents[1].name
            if re.fullmatch(r"\d+\.\d+\.\d+", version):
                candidates.append((tuple(map(int, version.split("."))), jar))
    if not candidates:
        raise ValueError("Android SDK build tools with apksigner are required for release verification.")

    java_home = os.environ.get("JAVA_HOME")
    java = Path(java_home) / "bin" / ("java.exe" if os.name == "nt" else "java") if java_home else "java"
    command = [str(java), "-jar", str(max(candidates)[1]), "verify", "--print-certs", str(apk.resolve())]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Could not run the Android APK signature verifier.") from error
    if result.returncode:
        raise ValueError("Android APK signature verification failed.")
    signers = re.findall(
        r"^(?:Signer #\d+|V\d+(?:\.\d+)? Signer(?: #\d+)?:) certificate SHA-256 digest: ([0-9a-f]{64})\s*$",
        result.stdout, re.MULTILINE | re.IGNORECASE,
    )
    if {digest.lower() for digest in signers} != {expected_signer.lower()}:
        raise ValueError("APK signing certificate mismatch with the expected release identity.")


def extract_apk_v2_signing_cert_sha256(apk_path: str | Path) -> str | None:
    """Extract the SHA-256 fingerprint of the primary signing certificate from the APK v2 signature block."""
    with open(apk_path, "rb") as f:
        data = f.read()
    eocd_pos = data.rfind(b"PK\x05\x06")
    if eocd_pos == -1:
        return None
    cd_offset = struct.unpack("<I", data[eocd_pos + 16:eocd_pos + 20])[0]
    magic = data[cd_offset - 16:cd_offset]
    if magic != b"APK Sig Block 42":
        return None
    block_size = struct.unpack("<Q", data[cd_offset - 24:cd_offset - 16])[0]
    block_start = cd_offset - 8 - block_size
    pos = block_start + 8
    while pos < cd_offset - 24:
        length, id_ = struct.unpack("<QI", data[pos:pos + 12])
        if id_ == 0x7109871a:  # APK Signature Scheme v2
            v2 = data[pos + 12:pos + 8 + length]
            signers_len = struct.unpack("<I", v2[:4])[0]
            v2_signers = v2[4:4 + signers_len]
            s_len = struct.unpack("<I", v2_signers[:4])[0]
            s = v2_signers[4:4 + s_len]
            sd_len = struct.unpack("<I", s[:4])[0]
            sig_data = s[4:4 + sd_len]
            digests_len = struct.unpack("<I", sig_data[:4])[0]
            certs_in_sd = sig_data[4 + digests_len:]
            certs_len = struct.unpack("<I", certs_in_sd[:4])[0]
            cert_1_len = struct.unpack("<I", certs_in_sd[4:8])[0]
            cert_1 = certs_in_sd[8:8 + cert_1_len]
            return hashlib.sha256(cert_1).hexdigest()
        pos += 8 + length
    return None


def _binary_xml_strings(raw: bytes) -> list[str]:
    """Read the UTF-8/UTF-16 string pool of an Android binary XML document."""
    off = 8
    while off + 20 <= len(raw):
        typ, header_size, size = struct.unpack_from("<HHI", raw, off)
        if size < header_size or off + size > len(raw):
            break
        if typ != 0x0001:  # RES_STRING_POOL_TYPE
            off += size
            continue
        string_count, _styles, flags, strings_start, _styles_start = struct.unpack_from(
            "<IIIII", raw, off + 8
        )
        utf8 = bool(flags & 0x100)
        offsets = struct.unpack_from(
            f"<{string_count}I", raw, off + header_size
        ) if string_count else ()
        strings: list[str] = []
        for rel in offsets:
            pos = off + strings_start + rel
            try:
                if utf8:
                    length = raw[pos]
                    pos += 1
                    if length & 0x80:
                        pos += 1
                    end = raw.index(0, pos, pos + length) if 0 in raw[pos:pos + length] else pos + length
                    strings.append(raw[pos:end].decode("utf-8", "replace"))
                else:
                    length = struct.unpack_from("<H", raw, pos)[0]
                    pos += 2
                    if length & 0x8000:
                        pos += 2
                    strings.append(
                        raw[pos:pos + length * 2].decode("utf-16-le", "replace")
                    )
            except (IndexError, ValueError):
                strings.append("")
        return strings
    return []


def extract_apk_manifest_versions(apk_path: str | Path) -> tuple[int | None, str | None]:
    """Read versionCode/versionName from the APK's own binary AndroidManifest.xml."""
    try:
        with zipfile.ZipFile(apk_path) as archive:
            raw = archive.read("AndroidManifest.xml")
    except (KeyError, OSError, zipfile.BadZipFile):
        return None, None
    if raw[:2] != b"\x03\x00":  # RES_XML_TYPE
        return None, None
    strings = _binary_xml_strings(raw)
    if not strings:
        return None, None
    off = 8
    code: int | None = None
    name: str | None = None
    while off + 16 <= len(raw):
        typ, header_size, size = struct.unpack_from("<HHI", raw, off)
        if size < header_size or off + size > len(raw):
            break
        if typ == 0x0102:  # RES_XML_START_ELEMENT_TYPE
            element_name = struct.unpack_from("<I", raw, off + 20)[0]
            if element_name < len(strings) and strings[element_name] == "manifest":
                attr_start, attr_size, attr_count = struct.unpack_from("<HHH", raw, off + 24)
                base = off + 16 + attr_start
                for index in range(attr_count):
                    ao = base + index * attr_size
                    if ao + 20 > off + size:
                        break
                    _ns, attr_name, raw_value = struct.unpack_from("<III", raw, ao)
                    data_type = raw[ao + 15]
                    data = struct.unpack_from("<I", raw, ao + 16)[0]
                    if attr_name >= len(strings):
                        continue
                    key = strings[attr_name]
                    if key == "versionCode":
                        if data_type == 0x10 and code is None:  # TYPE_INT_DEC
                            code = data
                        elif raw_value < len(strings):
                            try:
                                code = int(strings[raw_value])
                            except ValueError:
                                pass
                    elif key == "versionName" and name is None:
                        if raw_value < len(strings):
                            name = strings[raw_value]
                        elif data_type == 0x03 and data < len(strings):  # TYPE_STRING
                            name = strings[data]
                break
        off += size
    return code, name


def prepare(
    apk: str | Path,
    metadata: str | Path,
    destination: str | Path,
    aab: str | Path | None = None,
    expected_signer: str | None = None,
) -> dict:
    apk, metadata, destination = Path(apk), Path(metadata), Path(destination)
    element = json.loads(metadata.read_text(encoding="utf-8"))["elements"][0]
    code, name = int(element["versionCode"]), str(element["versionName"])
    if code <= 0 or not 0 < apk.stat().st_size <= 100 * 1024 * 1024:
        raise ValueError("Invalid APK version or size")

    # Never trust metadata alone: a stale output-metadata.json must not ship a
    # different APK under the wrong version number.
    apk_code, apk_name = extract_apk_manifest_versions(apk)
    if apk_code is None or apk_name is None:
        raise ValueError("Could not read versionCode/versionName from the APK manifest.")
    if apk_code != code:
        raise ValueError(
            f"APK versionCode {apk_code} does not match metadata versionCode {code}."
        )
    if apk_name != name:
        raise ValueError(
            f"APK versionName {apk_name!r} does not match metadata versionName {name!r}."
        )

    if expected_signer:
        verify_apk_signing_certificate(apk, expected_signer)

    destination.mkdir(parents=True, exist_ok=True)
    with apk.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {
        "version_code": code,
        "version_name": name,
        "sha256": digest,
        "size": apk.stat().st_size,
    }
    shutil.copyfile(apk, destination / "Zaya-Companion.apk")

    if aab:
        aab_path = Path(aab)
        if aab_path.is_file() and 0 < aab_path.stat().st_size <= 150 * 1024 * 1024:
            shutil.copyfile(aab_path, destination / "Zaya-Companion.aab")
            print(f"Included Google Play bundle: Zaya-Companion.aab ({aab_path.stat().st_size} bytes)")
        else:
            # Never drop an explicitly supplied bundle silently: the release
            # workflow uploads it as a named artifact.
            print(f"WARNING: --aab was supplied ({aab_path}) but is missing or oversized; "
                  "Zaya-Companion.aab will NOT be in the output.")

    (destination / "update.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (destination / "notes.md").write_text(
        f"Zaya Companion {name}\n\n"
        "Install Zaya-Companion.apk to upgrade your existing app. Pairing and settings stay in place.\n\n"
        "The app checks for future releases automatically and offers Update now. "
        "Android asks before installation.\n",
        encoding="utf-8",
    )
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apk", required=True)
    parser.add_argument("--metadata", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--aab", default=None, help="Optional path to app-release.aab")
    parser.add_argument("--expected-signer", default=EXPECTED_SIGNER_SHA256, help="Expected signing certificate SHA-256")
    arguments = parser.parse_args()
    result = prepare(
        arguments.apk,
        arguments.metadata,
        arguments.output,
        aab=arguments.aab,
        expected_signer=arguments.expected_signer,
    )
    print(f"Prepared Android {result['version_name']} (code {result['version_code']})")
