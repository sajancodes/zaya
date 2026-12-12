"""Secure local key storage using Windows DPAPI or Linux Secret Service.
Created and developed by Sajan Rai for Zaya.

Guarantees:
- API keys use Windows DPAPI, or authenticated encryption with a Linux desktop-vault key.
- New secrets never fall back to reversible base64 when secure storage is unavailable.
- Secrets are never logged or exposed in plain text in persistent storage files.
- Masking helper ensures safe UI display (e.g. ••••••••••••XYZ).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional

from core.runtime_paths import get_config_dir

_IS_WINDOWS = sys.platform == "win32"
_KEY_LOCK = threading.Lock()


def _secret_service_key(create: bool = False) -> str:
    """Use the desktop vault explicitly; never choose a plaintext keyring backend."""
    if not sys.platform.startswith('linux'):
        raise RuntimeError('Secure credential storage is unavailable on this platform')
    try:
        from cryptography.fernet import Fernet
        from keyring.backends.SecretService import Keyring
        with _KEY_LOCK:
            vault = Keyring()
            key = vault.get_password('Zaya', 'credential-encryption-v1')
            if not key and create:
                key = Fernet.generate_key().decode('ascii')
                vault.set_password('Zaya', 'credential-encryption-v1', key)
            if not key:
                raise RuntimeError('No credential encryption key')
            Fernet(key.encode('ascii'))  # Validate without logging key material.
            return key
    except Exception:
        raise RuntimeError('Unlock your Linux Secret Service keyring before saving credentials') from None

if _IS_WINDOWS:
    import ctypes
    import ctypes.wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_byte)),
        ]


def encrypt_secret(plaintext: str) -> str:
    """Encrypt with DPAPI or a key held by Linux Secret Service; fail closed.

    Returns a prefixed base64-encoded payload, e.g. 'dpapi:<b64>'.
    """
    if not plaintext:
        return ""

    raw_bytes = plaintext.encode("utf-8")

    if _IS_WINDOWS:
        try:
            in_blob = _DATA_BLOB(
                len(raw_bytes),
                ctypes.cast(ctypes.create_string_buffer(raw_bytes), ctypes.POINTER(ctypes.c_byte)),
            )
            out_blob = _DATA_BLOB()
            success = ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(in_blob),
                "zaya_key_vault",
                None,
                None,
                None,
                0,
                ctypes.byref(out_blob),
            )
            if not success:
                raise RuntimeError("CryptProtectData returned false")

            encrypted_bytes = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
            return "dpapi:" + base64.b64encode(encrypted_bytes).decode("ascii")
        except Exception as exc:
            raise RuntimeError(f"Windows DPAPI encryption failed: {exc}") from exc

    from cryptography.fernet import Fernet
    key = _secret_service_key(create=True)
    return 'secretservice:' + Fernet(key.encode('ascii')).encrypt(raw_bytes).decode('ascii')


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a secret string produced by encrypt_secret.

    Also transparently handles unencrypted legacy keys during migration.
    """
    if not ciphertext:
        return ""

    if ciphertext.startswith('secretservice:'):
        try:
            from cryptography.fernet import Fernet
            key = _secret_service_key()
            return Fernet(key.encode('ascii')).decrypt(ciphertext[len('secretservice:'):].encode('ascii')).decode('utf-8')
        except Exception:
            return ''

    # Legacy plain key (e.g. standard AIzaSy... key without prefix)
    if not (ciphertext.startswith("dpapi:") or ciphertext.startswith("b64:")):
        return ciphertext

    if ciphertext.startswith("dpapi:"):
        if not _IS_WINDOWS:
            return ""
        try:
            raw_encrypted = base64.b64decode(ciphertext[6:])
            in_blob = _DATA_BLOB(
                len(raw_encrypted),
                ctypes.cast(ctypes.create_string_buffer(raw_encrypted), ctypes.POINTER(ctypes.c_byte)),
            )
            out_blob = _DATA_BLOB()
            success = ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(in_blob),
                None,
                None,
                None,
                None,
                0,
                ctypes.byref(out_blob),
            )
            if not success:
                raise RuntimeError("CryptUnprotectData returned false")

            decrypted_bytes = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
            return decrypted_bytes.decode("utf-8")
        except Exception:
            return ""

    if ciphertext.startswith("b64:"):
        try:
            return base64.b64decode(ciphertext[4:]).decode("utf-8")
        except Exception:
            return ""

    return ciphertext


def mask_secret(secret: str, visible_suffix_len: int = 4) -> str:
    """Return a masked representation for UI display, e.g. '••••••••••••1234'."""
    if not secret:
        return "Not configured"
    clean = secret.strip()
    if len(clean) <= visible_suffix_len:
        return "•" * len(clean)
    suffix = clean[-visible_suffix_len:]
    bullet_count = max(8, min(24, len(clean) - visible_suffix_len))
    return ("•" * bullet_count) + suffix


def _config_file_path() -> Path:
    config_dir = get_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / "api_keys.json"


def store_provider_key(provider: str, key: str) -> None:
    """Store an encrypted API key for a specified provider (e.g. 'gemini', 'openai')."""
    provider = provider.strip().lower()
    if not provider:
        raise ValueError("Provider name cannot be empty")

    path = _config_file_path()
    from memory.config_manager import _update_config
    enc = encrypt_secret(key.strip())

    def save(data):
        prior = data.get("gemini_api_keys") or []
        if "encrypted_keys" not in data or not isinstance(data["encrypted_keys"], dict):
            data["encrypted_keys"] = {}

        data["encrypted_keys"][provider] = enc

        # Purge any legacy plaintext copies so secrets are never stored unencrypted
        for legacy_k in (f"{provider}_api_key", f"{provider}_key", f"{provider}_api_keys"):
            if legacy_k in data:
                del data[legacy_k]
        if provider == "custom" and "custom_api_key" in data:
            del data["custom_api_key"]
        if data.get("local_llm_provider") == provider and "local_llm_api_key" in data:
            del data["local_llm_api_key"]

        if provider == "gemini":
            data["gemini_api_key"] = enc
            data["gemini_api_keys"] = [enc]
            if isinstance(prior, list):
                for value in prior[1:]:
                    if isinstance(value, str) and value and decrypt_secret(value) != key.strip():
                        data["gemini_api_keys"].append(encrypt_secret(decrypt_secret(value)))
        elif provider == "openai":
            data["openai_api_key"] = enc
    _update_config(save, path=path, fallback_allowed=False)


def load_provider_key(provider: str) -> str:
    """Retrieve and decrypt the API key for a specified provider."""
    provider = provider.strip().lower()
    env_map = {
        "gemini": "GEMINI_API_KEY",
        "openai": "OPENAI_API_KEY",
        "groq": "GROQ_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }
    path = _config_file_path()
    if not path.is_file():
        env_var = env_map.get(provider)
        if env_var and os.environ.get(env_var):
            return os.environ[env_var].strip()
        return ""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""

    encrypted_keys = data.get("encrypted_keys", {})
    if isinstance(encrypted_keys, dict) and provider in encrypted_keys:
        return decrypt_secret(str(encrypted_keys[provider]))

    # Legacy key fallbacks
    if provider == "gemini":
        raw = data.get("gemini_api_key") or ""
        if isinstance(raw, str) and raw:
            return decrypt_secret(raw)
        keys_list = data.get("gemini_api_keys")
        if isinstance(keys_list, list) and keys_list:
            return decrypt_secret(str(keys_list[0]))
    elif provider == "openai":
        raw = data.get("openai_api_key") or ""
        if isinstance(raw, str) and raw:
            return decrypt_secret(raw)
    else:
        for legacy_k in (f"{provider}_api_key", f"{provider}_key", "custom_api_key" if provider == "custom" else None):
            if legacy_k and legacy_k in data:
                raw = data.get(legacy_k) or ""
                if isinstance(raw, str) and raw:
                    return decrypt_secret(raw)
        if data.get("local_llm_provider") == provider:
            raw = data.get("local_llm_api_key") or ""
            if isinstance(raw, str) and raw:
                return decrypt_secret(raw)

    env_var = env_map.get(provider)
    if env_var and os.environ.get(env_var):
        return os.environ[env_var].strip()

    return ""


def delete_provider_key(provider: str) -> bool:
    """Remove a configured provider key."""
    provider = provider.strip().lower()
    path = _config_file_path()
    if not path.is_file():
        return False

    from memory.config_manager import _update_config
    modified = False
    def remove(data):
        nonlocal modified
        if "encrypted_keys" in data and isinstance(data["encrypted_keys"], dict):
            if provider in data["encrypted_keys"]:
                del data["encrypted_keys"][provider]
                modified = True

        if provider == "gemini":
            if "gemini_api_key" in data:
                del data["gemini_api_key"]
                modified = True
            if "gemini_api_keys" in data:
                del data["gemini_api_keys"]
                modified = True
        elif provider == "openai":
            if "openai_api_key" in data:
                del data["openai_api_key"]
                modified = True

        for legacy_k in (f"{provider}_api_key", f"{provider}_key", f"{provider}_api_keys", "custom_api_key" if provider == "custom" else None):
            if legacy_k and legacy_k in data:
                del data[legacy_k]
                modified = True
        if data.get("local_llm_provider") == provider and "local_llm_api_key" in data:
            del data["local_llm_api_key"]
            modified = True
    _update_config(remove, path=path, fallback_allowed=False)

    return modified


def list_configured_providers() -> List[str]:
    """List all providers with configured API keys."""
    path = _config_file_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    providers = set()
    enc_map = data.get("encrypted_keys", {})
    if isinstance(enc_map, dict):
        for k, v in enc_map.items():
            if v:
                providers.add(k)
    if data.get("gemini_api_key") or data.get("gemini_api_keys"):
        providers.add("gemini")
    if data.get("openai_api_key"):
        providers.add("openai")

    return sorted(list(providers))
