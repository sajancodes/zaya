"""Windows Audio Endpoint & Per-Application Volume Manager.
Created and developed by Sajan Rai for Zaya.

Inspects active hardware audio devices, monitors per-application audio sessions,
and controls individual app volumes (e.g. Spotify, Chrome, Edge, Brave) without
affecting the master system volume.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
import warnings

from core.execution_policy import require_owner


from core.audio_com import com_audio


@com_audio
def _get_default_speakers() -> Dict[str, Any]:
    """Retrieve the primary default playback device name and volume."""
    try:
        from pycaw.pycaw import AudioUtilities
        spk = AudioUtilities.GetSpeakers()
        name = getattr(spk, "FriendlyName", "Default Speakers")
        vol_scalar = round(spk.EndpointVolume.GetMasterVolumeLevelScalar() * 100)
        return {"device": name, "volume_percent": vol_scalar}
    except Exception as e:
        return {"device": "Unknown", "volume_percent": 0, "error": str(e)}


@com_audio
def _list_active_devices() -> List[Dict[str, Any]]:
    """List all connected and active playback and capture audio devices."""
    devices = []
    try:
        from pycaw.pycaw import AudioUtilities, AudioDeviceState
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            all_devs = AudioUtilities.GetAllDevices()

        for d in all_devs:
            if hasattr(d, "FriendlyName") and getattr(d, "state", None) == AudioDeviceState.Active:
                name = d.FriendlyName
                is_mic = any(kw in name.lower() for kw in ("mic", "microphone", "input", "line in"))
                devices.append({
                    "name": name,
                    "id": getattr(d, "id", ""),
                    "type": "recording" if is_mic else "playback",
                })
    except Exception:
        raise
    return devices


@com_audio
def _list_app_sessions() -> List[Dict[str, Any]]:
    """List applications currently holding active audio sessions."""
    sessions_list = []
    try:
        from pycaw.pycaw import AudioUtilities
        for s in AudioUtilities.GetAllSessions():
            proc = getattr(s, "Process", None)
            if proc:
                try:
                    name = proc.name()
                    vol = s.SimpleAudioVolume
                    sessions_list.append({
                        "process": name,
                        "pid": proc.pid,
                        "volume_percent": round(vol.GetMasterVolume() * 100),
                        "muted": bool(vol.GetMute()),
                    })
                except Exception:
                    continue
    except Exception:
        raise
    return sessions_list


@com_audio
def _control_app_audio(app_name: str, volume: Optional[int] = None, mute: Optional[bool] = None) -> Dict[str, Any]:
    """Adjust volume or mute state for a specific application."""
    clean_target = app_name.lower().strip()
    if clean_target.endswith(".exe"):
        clean_target = clean_target[:-4]

    matched = []
    try:
        from pycaw.pycaw import AudioUtilities
        for s in AudioUtilities.GetAllSessions():
            proc = getattr(s, "Process", None)
            if proc:
                p_name = proc.name().lower()
                if clean_target in p_name:
                    vol = s.SimpleAudioVolume
                    if mute is not None:
                        vol.SetMute(1 if mute else 0, None)
                    if volume is not None:
                        clamped = max(0.0, min(float(volume) / 100.0, 1.0))
                        vol.SetMasterVolume(clamped, None)
                    matched.append({
                        "process": proc.name(),
                        "pid": proc.pid,
                        "volume_percent": round(vol.GetMasterVolume() * 100),
                        "muted": bool(vol.GetMute()),
                    })
    except Exception as e:
        return {"status": "error", "message": f"Failed to control app audio: {e}"}

    if not matched:
        return {
            "status": "error",
            "message": f"No active audio session found matching application '{app_name}'. Make sure the app is currently running and producing audio."
        }

    return {
        "status": "success",
        "app_name": app_name,
        "matched": matched,
    }


def _set_default_playback_device(device_id: str) -> None:
    """Set Windows default playback device for Console, Multimedia, and Communications roles."""
    import comtypes
    from comtypes import GUID, COMMETHOD, HRESULT
    from ctypes import POINTER
    from ctypes.wintypes import DWORD, LPCWSTR

    class IPolicyConfig(comtypes.IUnknown):
        _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
        _methods_ = (
            COMMETHOD([], HRESULT, "GetMixFormat", (["in"], LPCWSTR, "pwstrDeviceId"), (["out"], POINTER(comtypes.c_void_p), "ppFormat")),
            COMMETHOD([], HRESULT, "GetDeviceFormat", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_int, "bDefault"), (["out"], POINTER(comtypes.c_void_p), "ppFormat")),
            COMMETHOD([], HRESULT, "ResetDeviceFormat", (["in"], LPCWSTR, "pwstrDeviceId")),
            COMMETHOD([], HRESULT, "SetDeviceFormat", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_void_p, "pEndpointFormat"), (["in"], comtypes.c_void_p, "MixFormat")),
            COMMETHOD([], HRESULT, "GetProcessingPeriod", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_int, "bDefault"), (["out"], POINTER(comtypes.c_longlong), "pmftDefaultPeriod"), (["out"], POINTER(comtypes.c_longlong), "pmftMinimumPeriod")),
            COMMETHOD([], HRESULT, "SetProcessingPeriod", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], POINTER(comtypes.c_longlong), "pmftPeriod")),
            COMMETHOD([], HRESULT, "GetShareMode", (["in"], LPCWSTR, "pwstrDeviceId"), (["out"], POINTER(comtypes.c_void_p), "pMode")),
            COMMETHOD([], HRESULT, "SetShareMode", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_void_p, "mode")),
            COMMETHOD([], HRESULT, "GetPropertyValue", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_void_p, "key"), (["out"], POINTER(comtypes.c_void_p), "pv")),
            COMMETHOD([], HRESULT, "SetPropertyValue", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_void_p, "key"), (["in"], comtypes.c_void_p, "pv")),
            COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], DWORD, "role")),
            COMMETHOD([], HRESULT, "SetEndpointVisibility", (["in"], LPCWSTR, "pwstrDeviceId"), (["in"], comtypes.c_int, "bVisible")),
        )

    comtypes.CoInitialize()
    try:
        policy_config = comtypes.CoCreateInstance(
            GUID("{870af99c-171d-4f9e-af0d-e63df40c2bc9}"),
            interface=IPolicyConfig,
            clsctx=comtypes.CLSCTX_ALL,
        )
        for role in (0, 1, 2):
            policy_config.SetDefaultEndpoint(device_id, role)
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def _select_playback_endpoint(target: str, devices: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Select the best matching physical playback endpoint for 'headphone', 'speaker', or device name."""
    query = (target or "").lower().strip()
    if not query:
        return None
    playback = [d for d in devices if d.get("type") == "playback" and d.get("id")]
    if not playback:
        return None

    headphone_aliases = ("headphone", "headphones", "headset", "earphone", "earphones", "airpods", "buds")
    speaker_aliases = ("speaker", "speakers")
    wants_virtual = "virtual" in query or "cable" in query

    def _is_virtual(name: str) -> bool:
        low = name.lower()
        return any(v in low for v in ("virtual", "cable", "audiorelay", "nahimic"))

    pool = playback if wants_virtual else ([d for d in playback if not _is_virtual(d["name"])] or playback)

    if query in headphone_aliases:
        for d in pool:
            if any(k in d["name"].lower() for k in ("headphone", "headset", "earphone", "airpods", "buds")):
                return d
    elif query in speaker_aliases:
        for d in pool:
            if "speaker" in d["name"].lower():
                return d

    for d in pool:
        if query in d["name"].lower():
            return d
    return None


def _switch_output_device(target: str) -> Dict[str, Any]:
    """Switch Windows default playback device and Zaya's output device, then verify the active endpoint."""
    devs = _list_active_devices()
    chosen = _select_playback_endpoint(target, devs)
    if not chosen:
        playback_names = [d["name"] for d in devs if d.get("type") == "playback"]
        return {
            "status": "error",
            "message": f"No active playback device matching '{target}'. Available: {', '.join(playback_names) or 'none'}.",
        }
    try:
        _set_default_playback_device(chosen["id"])
    except Exception as exc:
        return {"status": "error", "message": f"Failed to switch Windows audio output to '{chosen['name']}': {exc}"}

    current = _get_default_speakers()
    active_name = str(current.get("device") or "")
    if chosen["name"].lower() not in active_name.lower() and active_name.lower() not in chosen["name"].lower():
        return {
            "status": "error",
            "message": f"Audio switch unverified: requested '{chosen['name']}', active default is '{active_name}'.",
        }

    try:
        from memory.config_manager import save_output_device
        save_output_device(chosen["name"])
    except Exception:
        pass
    try:
        from core.event_bus import bus
        bus.publish("audio.output.changed", device=chosen["name"])
    except Exception:
        pass

    return {
        "status": "success",
        "summary": f"Switched audio output to {chosen['name']}.",
        "data": {"device": chosen["name"], "id": chosen["id"], "verified_default": active_name},
    }


def audio_switcher(parameters: dict, **_kwargs) -> str:
    """Dispatches audio device discovery and per-app volume adjustments."""
    require_owner()
    action = str(parameters.get("action") or "summary").lower().strip()
    app_name = parameters.get("app") or parameters.get("app_name")
    volume = parameters.get("volume")
    if volume is not None:
        volume = int(volume)

    # 1. List Hardware Devices
    if action in ("devices", "list_devices", "hardware"):
        devs = _list_active_devices()
        playback = [d["name"] for d in devs if d["type"] == "playback"]
        recording = [d["name"] for d in devs if d["type"] == "recording"]
        summary = f"Active Audio Endpoints: {len(playback)} playback device(s) ({', '.join(playback)}), {len(recording)} microphone(s)."
        return json.dumps({"status": "success", "summary": summary, "data": devs}, indent=2)

    # 2. List Application Audio Sessions
    if action in ("app_sessions", "sessions", "apps"):
        sessions = _list_app_sessions()
        if sessions:
            summary = f"Active app audio sessions: " + ", ".join(f"{s['process']} ({s['volume_percent']}%, {'muted' if s['muted'] else 'unmuted'})" for s in sessions)
        else:
            summary = "No applications are currently holding active audio output sessions."
        return json.dumps({"status": "success", "summary": summary, "data": sessions}, indent=2)

    # 3. Set Specific App Volume
    if action in ("set_app_volume", "app_volume"):
        if not app_name:
            return json.dumps({"status": "error", "message": "Must provide 'app' name to set volume."}, indent=2)
        if volume is None:
            return json.dumps({"status": "error", "message": "Must provide 'volume' percentage (0-100)."}, indent=2)
        res = _control_app_audio(app_name, volume=volume)
        if res.get("status") == "success":
            res["summary"] = f"Set {app_name} volume to {volume}%."
        return json.dumps(res, indent=2)

    # 4. Mute Specific App
    if action in ("mute_app", "mute"):
        if not app_name:
            return json.dumps({"status": "error", "message": "Must provide 'app' name to mute."}, indent=2)
        res = _control_app_audio(app_name, mute=True)
        if res.get("status") == "success":
            res["summary"] = f"Muted {app_name}."
        return json.dumps(res, indent=2)

    # 5. Unmute Specific App
    if action in ("unmute_app", "unmute"):
        if not app_name:
            return json.dumps({"status": "error", "message": "Must provide 'app' name to unmute."}, indent=2)
        res = _control_app_audio(app_name, mute=False)
        if res.get("status") == "success":
            res["summary"] = f"Unmuted {app_name}."
        return json.dumps(res, indent=2)

    # 6. Switch Playback Output Device (Headphones / Speakers)
    if action in ("switch_output", "switch_device", "set_output", "switch"):
        target_dev = str(parameters.get("device") or parameters.get("target") or parameters.get("output_device") or "").strip()
        if not target_dev:
            return json.dumps({"status": "error", "message": "Must provide 'device' (e.g. 'headphones' or 'speakers')."}, indent=2)
        return json.dumps(_switch_output_device(target_dev), indent=2)

    # 7. Audio Ecosystem Summary
    if action == "summary":
        spk = _get_default_speakers()
        if spk.get("error"):
            return json.dumps({"status": "error", "message": spk["error"]})
        devs = _list_active_devices()
        sessions = _list_app_sessions()
        summary = (
            f"Audio Summary: Output through '{spk.get('device')}' at {spk.get('volume_percent')}%. "
            f"{len(devs)} active device(s), {len(sessions)} app session(s) active."
        )
        return json.dumps({
            "status": "success",
            "summary": summary,
            "data": {
                "default_speakers": spk,
                "devices": devs,
                "app_sessions": sessions,
            }
        }, indent=2)

    return json.dumps({
        "status": "error",
        "message": f"Unknown action '{action}'. Choose from: summary, devices, switch_output, app_sessions, set_app_volume, mute_app, unmute_app."
    }, indent=2)


TOOL = {
    "name": "audio_switcher",
    "description": "Switch Windows and Zaya audio output between headphones and speakers, inspect active hardware audio playback and recording endpoints, list applications playing audio, and control individual application volumes or mute states.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["summary", "devices", "switch_output", "app_sessions", "set_app_volume", "mute_app", "unmute_app"],
                "description": "Audio management action (default: 'summary'). Use 'switch_output' to switch sound to headphones or speakers.",
            },
            "device": {
                "type": "STRING",
                "description": "Target playback device for 'switch_output' (e.g. 'headphones', 'speakers', or device name).",
            },
            "app": {
                "type": "STRING",
                "description": "Name of the target application (e.g. 'Spotify', 'Chrome', 'Edge', 'Brave').",
            },
            "volume": {
                "type": "INTEGER",
                "description": "Target volume percentage (0 to 100) for the application.",
            },
        },
    },
    "handler": audio_switcher,
}
