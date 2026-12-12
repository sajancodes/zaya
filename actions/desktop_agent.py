"""Desktop Agent & Native UI Automation.
Created and developed by Sajan Rai for Zaya.

Provides fast, headless, ref-based native desktop automation via agent-desktop
(Vercel Labs) and Windows UI Automation (UIA / COM). Eliminates slow screenshot vision
loops and prevents mouse-cursor hijacking during autonomous computer control tasks.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import logging
import os
import platform
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── Desktop Station Attachment ────────────────────────────────────────────────
def _attach_to_default_desktop() -> bool:
    """Ensure current calling thread is attached to user's interactive desktop."""
    if platform.system() != "Windows":
        return True
    try:
        user32 = ctypes.windll.user32
        GENERIC_ALL = 0x10000000
        DESKTOP_ALL = 0x01FF
        hdesk = user32.OpenDesktopW("Default", 0, False, DESKTOP_ALL)
        if hdesk:
            res = user32.SetThreadDesktop(hdesk)
            return bool(res)
    except Exception as e:
        logger.debug("Desktop attach warning: %s", e)
    return False


# ── Executable Discovery ──────────────────────────────────────────────────────
def _find_agent_desktop_exe() -> Optional[str]:
    """Find installed agent-desktop CLI binary, prioritizing native executable on Windows."""
    # Priority 1: Check direct node_modules bin location on Windows
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        direct_exe = os.path.join(
            appdata,
            "npm",
            "node_modules",
            "agent-desktop",
            "bin",
            "agent-desktop-win32-x64.exe",
        )
        if os.path.exists(direct_exe):
            return direct_exe

    # Priority 2: Check standard npm global path
    npm_bin = shutil.which("agent-desktop")
    if npm_bin and os.path.exists(npm_bin):
        if npm_bin.lower().endswith(".cmd") or npm_bin.lower().endswith(".ps1"):
            # Check sibling node_modules binary first to bypass shell wrapper overhead
            candidate = os.path.join(os.path.dirname(npm_bin), "node_modules", "agent-desktop", "bin", "agent-desktop-win32-x64.exe")
            if os.path.exists(candidate):
                return candidate
        return npm_bin

    return None


def _run_cli(args: List[str], timeout: float = 15.0) -> Dict[str, Any]:
    """Execute agent-desktop CLI command and return JSON envelope."""
    exe = _find_agent_desktop_exe()
    if not exe:
        return {
            "ok": False,
            "error": {
                "code": "BINARY_NOT_FOUND",
                "message": "agent-desktop CLI not found. Run: npm install -g agent-desktop",
            },
        }

    _attach_to_default_desktop()
    cmd = [exe] + args
    try:
        creationflags = 0
        startupinfo = None
        if platform.system() == "Windows":
            creationflags = subprocess.CREATE_NO_WINDOW
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            startupinfo.lpDesktop = r"WinSta0\Default"

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        stdout = proc.stdout.strip()
        if stdout:
            # Parse last valid JSON line
            for line in reversed(stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
        return {
            "ok": proc.returncode == 0,
            "data": {"stdout": stdout},
            "error": {"message": proc.stderr.strip() if proc.returncode != 0 else ""},
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "TIMEOUT", "message": f"Command timed out after {timeout}s"}}
    except Exception as e:
        return {"ok": False, "error": {"code": "EXEC_ERROR", "message": str(e)}}


# ── In-Process UIA Cache & Engine ─────────────────────────────────────────────
_LAST_SNAPSHOT_REFS: Dict[str, Any] = {}
_LAST_SNAPSHOT_TIME: float = 0.0


def _build_inprocess_snapshot(app_name: Optional[str] = None) -> Dict[str, Any]:
    """Lightweight in-process fallback snapshot using native Win32/UIA when CLI is unavailable."""
    global _LAST_SNAPSHOT_REFS, _LAST_SNAPSHOT_TIME
    _attach_to_default_desktop()

    windows_list = []
    _LAST_SNAPSHOT_REFS.clear()
    snapshot_id = f"s{int(time.time() * 1000)}"

    if platform.system() == "Windows":
        try:
            user32 = ctypes.windll.user32
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def enum_cb(hwnd, _lparam):
                if user32.IsWindowVisible(hwnd):
                    length = user32.GetWindowTextLengthW(hwnd)
                    if length > 0:
                        buf = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(hwnd, buf, length + 1)
                        title = buf.value.strip()
                        if title and title not in ("Program Manager", "Settings", "Windows Shell Experience Host"):
                            rect = wintypes.RECT()
                            user32.GetWindowRect(hwnd, ctypes.byref(rect))
                            ref_id = f"@{snapshot_id}:w{hwnd}"
                            item = {
                                "ref_id": ref_id,
                                "hwnd": hwnd,
                                "title": title,
                                "name": title,
                                "role": "window",
                                "bounds": {
                                    "x": rect.left,
                                    "y": rect.top,
                                    "w": rect.right - rect.left,
                                    "h": rect.bottom - rect.top,
                                },
                            }
                            if not app_name or app_name.lower() in title.lower():
                                windows_list.append(item)
                                _LAST_SNAPSHOT_REFS[ref_id] = item

                                # Also enumerate child controls inside this window
                                def enum_child_cb(child_hwnd, _lparam2):
                                    if user32.IsWindowVisible(child_hwnd):
                                        c_len = user32.GetWindowTextLengthW(child_hwnd)
                                        c_buf = ctypes.create_unicode_buffer(c_len + 1)
                                        if c_len > 0:
                                            user32.GetWindowTextW(child_hwnd, c_buf, c_len + 1)
                                        c_text = c_buf.value.strip()

                                        cls_buf = ctypes.create_unicode_buffer(128)
                                        user32.GetClassNameW(child_hwnd, cls_buf, 128)
                                        cls_name = cls_buf.value.strip().lower()

                                        c_rect = wintypes.RECT()
                                        user32.GetWindowRect(child_hwnd, ctypes.byref(c_rect))
                                        cw = c_rect.right - c_rect.left
                                        ch = c_rect.bottom - c_rect.top
                                        if cw > 4 and ch > 4:
                                            role = "button" if "button" in cls_name else ("textfield" if "edit" in cls_name else "control")
                                            c_ref = f"@{snapshot_id}:c{child_hwnd}"
                                            child_item = {
                                                "ref_id": c_ref,
                                                "hwnd": child_hwnd,
                                                "parent_hwnd": hwnd,
                                                "title": c_text or cls_name,
                                                "name": c_text,
                                                "class": cls_name,
                                                "role": role,
                                                "bounds": {"x": c_rect.left, "y": c_rect.top, "w": cw, "h": ch},
                                            }
                                            _LAST_SNAPSHOT_REFS[c_ref] = child_item
                                    return True

                                try:
                                    user32.EnumChildWindows(hwnd, WNDENUMPROC(enum_child_cb), 0)
                                except Exception:
                                    pass
                return True

            user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
        except Exception as e:
            logger.debug("EnumWindows fallback error: %s", e)

    _LAST_SNAPSHOT_TIME = time.time()
    return {
        "ok": True,
        "command": "snapshot",
        "data": {
            "snapshot_id": snapshot_id,
            "windows": windows_list,
            "elements_indexed": len(_LAST_SNAPSHOT_REFS),
            "count": len(windows_list),
        },
    }


# ── Public API Methods ────────────────────────────────────────────────────────
def desktop_status() -> Dict[str, Any]:
    """Check agent-desktop installation, permissions, and supported surfaces."""
    res = _run_cli(["status"])
    if not res.get("ok"):
        # Return synthesized status
        return {
            "ok": True,
            "status": "active_inprocess",
            "platform": platform.system().lower(),
            "inprocess_uia": True,
        }
    return res


def desktop_snapshot(
    app: Optional[str] = None,
    interactive_only: bool = True,
    compact: bool = True,
    skeleton: bool = False,
    root: Optional[str] = None,
    surface: str = "window",
    timeout_ms: int = 10000,
) -> Dict[str, Any]:
    """Capture application accessibility tree as structured JSON with unique @ref IDs.

    Args:
        app: Application name or process image (e.g. 'notepad', 'calc', 'brave')
        interactive_only: Only return actionable controls (buttons, fields, menus)
        compact: Collapse single-child unnamed wrappers
        skeleton: Shallow tree preview with child counts
        root: Starting element reference ID
        surface: Surface type ('window', 'menu', 'desktop', 'taskbar')
        timeout_ms: Observation deadline in milliseconds (defaults to 10s; 15s for browsers)
    """
    # Chromium/Brave apps need ample settle budget to dynamically build the UIA tree
    if app and any(b in app.lower() for b in ("brave", "chrome", "edge", "electron")):
        timeout_ms = max(timeout_ms, 15000)

    args = ["snapshot"]
    if app:
        args.extend(["--app", app])
    if interactive_only:
        args.append("-i")
    if compact:
        args.append("--compact")
    if skeleton:
        args.append("--skeleton")
    if root:
        args.extend(["--root", root])
    if surface != "window":
        args.extend(["--surface", surface])
    args.extend(["--timeout-ms", str(timeout_ms)])

    res = _run_cli(args, timeout=float(timeout_ms) / 1000.0 + 5.0)
    if not res.get("ok"):
        # Fall back to in-process snapshot
        return _build_inprocess_snapshot(app_name=app)
    return res


def desktop_find(
    role: Optional[str] = None,
    name: Optional[str] = None,
    value: Optional[str] = None,
    app: Optional[str] = None,
    window_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Find specific elements in the accessibility tree by role, name, or value."""
    args = ["find"]
    if role:
        args.extend(["--role", role])
    if name:
        args.extend(["--name", name])
    if value:
        args.extend(["--value", value])
    if app:
        args.extend(["--app", app])
    if window_id:
        args.extend(["--window-id", window_id])
    res = _run_cli(args)
    _data = res.get("data") if isinstance(res.get("data"), dict) else {}
    if not res.get("ok") or not _data.get("matches"):
        # Check in cached in-process snapshot refs
        matches = []
        for ref_id, item in _LAST_SNAPSHOT_REFS.items():
            t = (item.get("title") or item.get("name") or "").lower()
            r = (item.get("role") or "").lower()
            v = str(item.get("value") or "").lower()
            match_name = not name or name.lower() in t
            match_role = not role or role.lower() in r
            match_val = not value or value.lower() in v
            if match_name and match_role and match_val:
                matches.append(item)
        if matches:
            return {"ok": True, "command": "find", "data": {"matches": matches, "count": len(matches)}}
    return res


def desktop_click(ref: str, headed: bool = False) -> Dict[str, Any]:
    """Click an element reference headlessly via UIA invoke pattern (no cursor movement)."""
    args = ["click", ref]
    if headed:
        args.append("--headed")
    res = _run_cli(args)
    if not res.get("ok") and ref in _LAST_SNAPSHOT_REFS:
        # Fallback to Win32 click on cached bounds
        item = _LAST_SNAPSHOT_REFS[ref]
        bounds = item.get("bounds", {})
        cx = bounds.get("x", 0) + bounds.get("w", 0) // 2
        cy = bounds.get("y", 0) + bounds.get("h", 0) // 2
        from actions.computer_control import _native_win32_click
        if _native_win32_click(cx, cy):
            return {"ok": True, "disposition": {"delivery": "delivered_inprocess_fallback"}}
    return res


def desktop_type(ref: str, text: str, headed: bool = True) -> Dict[str, Any]:
    """Type text into a target field."""
    # On Windows, typing keystrokes via SendInput uses --headed.
    # agent-desktop CLI syntax is: type [OPTIONS] <REF> [TEXT]
    args = ["type"]
    if headed:
        args.append("--headed")
    args.extend([ref, text])
    res = _run_cli(args)
    if not res.get("ok") and ref in _LAST_SNAPSHOT_REFS:
        # In-process fallback: click target then type via ghost_keyboard
        desktop_click(ref, headed=True)
        time.sleep(0.04)
        from actions.ghost_keyboard import inject_text
        if inject_text(text):
            return {"ok": True, "disposition": {"delivery": "delivered_inprocess_fallback"}}
    return res


def desktop_set_value(ref: str, value: str) -> Dict[str, Any]:
    """Directly set field value headlessly via UIA ValuePattern (instant, no typing)."""
    res = _run_cli(["set-value", ref, value])
    if not res.get("ok"):
        return desktop_type(ref, value, headed=True)
    return res


def desktop_clear(ref: str) -> Dict[str, Any]:
    """Clear field value to empty string."""
    return _run_cli(["clear", ref])


def desktop_press(keys: str, app: Optional[str] = None) -> Dict[str, Any]:
    """Send key combination (e.g. 'ctrl+s', 'enter', 'tab')."""
    args = ["press", keys]
    if app:
        args.extend(["--app", app])
    return _run_cli(args)


def desktop_wait(
    element_ref: Optional[str] = None,
    window: Optional[str] = None,
    text: Optional[str] = None,
    timeout_ms: int = 5000,
) -> Dict[str, Any]:
    """Wait for an element, window, or text to become available."""
    args = ["wait"]
    if element_ref:
        args.extend(["--element", element_ref, "--predicate", "actionable"])
    if window:
        args.extend(["--window", window])
    if text:
        args.extend(["--text", text])
    args.extend(["--timeout", str(timeout_ms)])
    return _run_cli(args, timeout=float(timeout_ms) / 1000.0 + 2.0)


def desktop_list_windows(app: Optional[str] = None) -> List[Dict[str, Any]]:
    """List open top-level application windows."""
    args = ["list-windows"]
    if app:
        args.extend(["--app", app])
    res = _run_cli(args)
    if res.get("ok") and isinstance(res.get("data"), list):
        return res["data"]
    # Fallback to window_manager visible windows
    from actions.window_manager import _list_visible_windows
    return _list_visible_windows()


def desktop_list_apps() -> List[Dict[str, Any]]:
    """List running GUI applications."""
    res = _run_cli(["list-apps"])
    if res.get("ok") and isinstance(res.get("data"), list):
        return res["data"]
    # Return unique running apps from visible windows
    windows = desktop_list_windows()
    apps: Dict[str, Dict[str, Any]] = {}
    for w in windows:
        title = w.get("title", "")
        if title:
            app_id = title.split(" - ")[-1] if " - " in title else title
            apps[app_id] = {"title": title, "hwnd": w.get("hwnd", 0)}
    return list(apps.values())


def desktop_focus_window(title_or_app: str) -> Dict[str, Any]:
    """Bring a window to foreground focus."""
    res = _run_cli(["focus-window", "--app", title_or_app])
    if not res.get("ok"):
        from actions.window_manager import window_manager
        wm_res = window_manager({"action": "focus", "title": title_or_app})
        return {"ok": "Focused" in wm_res, "message": wm_res}
    return res


def desktop_launch(app_name: str, activate: bool = True) -> Dict[str, Any]:
    """Launch application and optionally wait for its window."""
    args = ["launch", app_name]
    if activate:
        args.append("--activate")
    res = _run_cli(args)
    if not res.get("ok"):
        # Fallback to os.startfile / subprocess
        try:
            if platform.system() == "Windows":
                os.startfile(app_name)
                return {"ok": True, "message": f"Launched {app_name} via system shell"}
        except Exception as e:
            return {"ok": False, "error": {"message": str(e)}}
    return res


# ── Zaya Action Dispatcher ───────────────────────────────────────────────────
def desktop_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """Zaya Action Handler for full autonomous desktop automation.

    Actions:
      status        : check adapter health & capabilities
      snapshot      : capture accessibility tree with @refs
      find          : search elements by role/name/value
      click         : click an element by @ref
      type          : insert text into a target field
      set_value     : directly set field value headlessly
      clear         : clear field contents
      press         : send key combination (e.g. 'ctrl+s')
      wait          : wait for condition or element
      list_windows  : list active windows
      list_apps     : list running GUI apps
      focus_window  : bring window to foreground
      launch        : launch a desktop application
    """
    action = parameters.get("action", "").lower().strip()
    app = parameters.get("app")
    ref = parameters.get("ref")
    text = parameters.get("text", "")
    value = parameters.get("value", "")
    keys = parameters.get("keys", "")
    role = parameters.get("role")
    name = parameters.get("name")
    headed = parameters.get("headed", False)

    if action == "status":
        res = desktop_status()
        return json.dumps(res, indent=2)

    if action == "snapshot":
        res = desktop_snapshot(
            app=app,
            interactive_only=parameters.get("interactive_only", True),
            compact=parameters.get("compact", True),
            skeleton=parameters.get("skeleton", False),
            root=parameters.get("root"),
            surface=parameters.get("surface", "window"),
        )
        return json.dumps(res, indent=2)

    if action == "find":
        res = desktop_find(role=role, name=name, value=value, app=app)
        return json.dumps(res, indent=2)

    if action == "click":
        if not ref:
            return "Error: 'ref' parameter (e.g. '@s1:e5') required for click."
        res = desktop_click(ref=ref, headed=headed)
        return json.dumps(res, indent=2)

    if action in ("type", "smart_type"):
        if not ref:
            return "Error: 'ref' parameter required for typing."
        res = desktop_type(ref=ref, text=text, headed=True)
        return json.dumps(res, indent=2)

    if action == "set_value":
        if not ref:
            return "Error: 'ref' parameter required for set_value."
        res = desktop_set_value(ref=ref, value=value)
        return json.dumps(res, indent=2)

    if action == "clear":
        if not ref:
            return "Error: 'ref' parameter required for clear."
        res = desktop_clear(ref=ref)
        return json.dumps(res, indent=2)

    if action == "press":
        combo = keys or parameters.get("key", "")
        if not combo:
            return "Error: 'keys' parameter (e.g. 'ctrl+s') required for press."
        res = desktop_press(keys=combo, app=app)
        return json.dumps(res, indent=2)

    if action == "wait":
        res = desktop_wait(
            element_ref=ref,
            window=parameters.get("window"),
            text=parameters.get("text"),
            timeout_ms=int(parameters.get("timeout_ms", 5000)),
        )
        return json.dumps(res, indent=2)

    if action == "list_windows":
        windows = desktop_list_windows(app=app)
        return json.dumps(windows, indent=2)

    if action == "list_apps":
        apps = desktop_list_apps()
        return json.dumps(apps, indent=2)

    if action == "focus_window":
        title = parameters.get("title") or app or ""
        if not title:
            return "Error: 'title' or 'app' required for focus_window."
        res = desktop_focus_window(title)
        return json.dumps(res, indent=2)

    if action == "launch":
        if not app:
            return "Error: 'app' parameter required for launch."
        res = desktop_launch(app, activate=parameters.get("activate", True))
        return json.dumps(res, indent=2)

    return f"Unknown desktop action '{action}'. Valid actions: status, snapshot, find, click, type, set_value, clear, press, wait, list_windows, list_apps, focus_window, launch."


TOOL = {
    "name": "desktop_control",
    "description": (
        "High-performance native desktop automation via agent-desktop and Windows UI Automation. "
        "Allows headless, ref-based UI inspection (snapshot) and interaction (click, type, set_value) "
        "without hijacking the user's mouse cursor."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "status | snapshot | find | click | type | set_value | clear | press | wait | list_windows | list_apps | focus_window | launch",
            },
            "app": {
                "type": "STRING",
                "description": "Application image name (e.g. 'notepad', 'calc', 'brave')",
            },
            "ref": {
                "type": "STRING",
                "description": "Element reference ID from snapshot (e.g. '@s1:e5')",
            },
            "text": {
                "type": "STRING",
                "description": "Text to type into input field",
            },
            "value": {
                "type": "STRING",
                "description": "Value to set directly on control",
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination (e.g. 'ctrl+s', 'enter')",
            },
            "role": {
                "type": "STRING",
                "description": "Element role filter for find (e.g. 'button', 'textfield')",
            },
            "name": {
                "type": "STRING",
                "description": "Element name filter for find",
            },
            "headed": {
                "type": "BOOLEAN",
                "description": "Whether to permit real cursor movement/focus side effects (default: false)",
            },
            "interactive_only": {
                "type": "BOOLEAN",
                "description": "Filter snapshot to interactive elements only (default: true)",
            },
            "compact": {
                "type": "BOOLEAN",
                "description": "Collapse single-child wrappers in snapshot (default: true)",
            },
            "skeleton": {
                "type": "BOOLEAN",
                "description": "Return shallow overview of windows (default: false)",
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window",
            },
        },
        "required": ["action"],
    },
    "handler": desktop_control,
}
