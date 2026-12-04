"""Instant WhatsApp Web caller via Brave browser and Chrome DevTools Protocol (CDP).

Supports sub-second / millisecond audio and video calling through WhatsApp Web
running in Brave. Uses CDP (port 9222) for zero-latency DOM injection and
brings the active call window to the foreground.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("ZayaWhatsAppWebCaller")

CDP_PORT = 9222
WHATSAPP_WEB_URL = "https://web.whatsapp.com"


def find_brave_executable() -> Optional[Path]:
    """Find the Brave browser binary on Windows or system PATH."""
    override = os.environ.get("ZAYA_BRAVE_PATH")
    if override:
        override_path = Path(override)
        if override_path.is_file():
            return override_path.resolve()

    candidates = [
        Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
        Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ]
    
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe")
        
    for p in candidates:
        if p.is_file():
            return p.resolve()
            
    which_path = shutil.which("brave") or shutil.which("brave.exe")
    if which_path:
        return Path(which_path).resolve()
        
    return None


def get_brave_whatsapp_profile_dir() -> Path:
    """Return persistent user data directory for Zaya's WhatsApp Web session in Brave."""
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    profile_dir = Path(local_app_data) / "zaya" / "brave_whatsapp_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return profile_dir


def get_cdp_base_url() -> str:
    """Detect and return working CDP base URL (resolving localhost, 127.0.0.1, or ::1)."""
    for host in ("localhost", "127.0.0.1", "[::1]"):
        try:
            req = urllib.request.Request(f"http://{host}:{CDP_PORT}/json/version", headers={"User-Agent": "ZayaCaller"})
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status == 200:
                    return f"http://{host}:{CDP_PORT}"
        except Exception:
            pass
    return f"http://localhost:{CDP_PORT}"


def is_cdp_available() -> bool:
    """Check if CDP port is responding on any local address."""
    for host in ("localhost", "127.0.0.1", "[::1]"):
        try:
            req = urllib.request.Request(f"http://{host}:{CDP_PORT}/json/version", headers={"User-Agent": "ZayaCaller"})
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
    return False


def get_cdp_targets() -> List[Dict[str, Any]]:
    """Retrieve list of targets/tabs from CDP endpoint."""
    base_url = get_cdp_base_url()
    try:
        req = urllib.request.Request(f"{base_url}/json", headers={"User-Agent": "ZayaCaller"})
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            data = resp.read().decode("utf-8")
            return json.loads(data)
    except Exception:
        return []


def bring_whatsapp_window_to_front() -> bool:
    """Bring the Brave WhatsApp Web window to the foreground."""
    try:
        import win32gui
        import win32con
        
        found = False
        def enum_cb(hwnd, _):
            nonlocal found
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                if "whatsapp" in title.lower() or "brave" in title.lower():
                    try:
                        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                        win32gui.SetForegroundWindow(hwnd)
                        found = True
                    except Exception:
                        pass
            return True
        win32gui.EnumWindows(enum_cb, None)
        return found
    except Exception:
        return False


class WhatsAppWebCaller:
    """Controls WhatsApp Web in Brave for instant calling."""

    def __init__(self, brave_path: Optional[Path] = None):
        self.brave_path = brave_path or find_brave_executable()
        self.profile_dir = get_brave_whatsapp_profile_dir()
        self._lock = threading.Lock()

    def launch_brave_whatsapp(self, url: str) -> bool:
        """Launch Brave with remote debugging port enabled directly navigating to URL."""
        if not self.brave_path or not self.brave_path.exists():
            logger.error("Brave executable not found.")
            return False

        args = [
            str(self.brave_path),
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={CDP_PORT}",
            f"--app={url}",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        try:
            subprocess.Popen(args, close_fds=True)
            return True
        except Exception as e:
            logger.error(f"Failed to launch Brave: {e}")
            return False

    def find_or_create_whatsapp_tab(self, target_url: str) -> Optional[Dict[str, Any]]:
        """Find an existing WhatsApp Web tab or create one via CDP / launch."""
        targets = get_cdp_targets()
        for t in targets:
            if t.get("type") == "page" and "web.whatsapp.com" in t.get("url", ""):
                return t

        base_url = get_cdp_base_url()
        try:
            new_url = f"{base_url}/json/new?{target_url}"
            req = urllib.request.Request(new_url, headers={"User-Agent": "ZayaCaller"}, method="PUT")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = resp.read().decode("utf-8")
                return json.loads(data)
        except Exception:
            pass

        if self.launch_brave_whatsapp(target_url):
            for _ in range(25):
                time.sleep(0.2)
                targets = get_cdp_targets()
                for t in targets:
                    if t.get("type") == "page" and "web.whatsapp.com" in t.get("url", ""):
                        return t
        return None

    def call_via_cdp_sync(
        self,
        phone_number: str,
        call_type: str = "audio",
        contact_name: str = ""
    ) -> Dict[str, Any]:
        """Synchronously execute call via CDP."""
        return asyncio.run(self.call_via_cdp(phone_number, call_type, contact_name))

    async def call_via_cdp(
        self,
        phone_number: str,
        call_type: str = "audio",
        contact_name: str = ""
    ) -> Dict[str, Any]:
        """Connect to WhatsApp Web via WebSocket CDP, search/switch contact, and click the call button."""
        clean_phone = re.sub(r"[^\d+]", "", phone_number).lstrip("+")
        if not clean_phone:
            return {"status": "failed", "error": "Invalid phone number"}

        is_video = "video" in call_type.lower()
        call_label = "video" if is_video else "voice"
        target_chat_url = f"https://web.whatsapp.com/send?phone={clean_phone}"

        tab = self.find_or_create_whatsapp_tab(target_chat_url)
        if not tab or not tab.get("webSocketDebuggerUrl"):
            return self._fallback_browser_launch(clean_phone, contact_name, call_label)

        ws_url = tab["webSocketDebuggerUrl"]
        base_url = get_cdp_base_url()
        host_port = base_url.replace("http://", "")
        if "ws://" in ws_url:
            ws_url = re.sub(r"ws://[^/]+", f"ws://{host_port}", ws_url)

        tab_id = tab.get("id")
        if tab_id:
            try:
                act_url = f"{base_url}/json/activate/{tab_id}"
                req = urllib.request.Request(act_url, headers={"User-Agent": "ZayaCaller"})
                urllib.request.urlopen(req, timeout=1.0)
            except Exception:
                pass

        bring_whatsapp_window_to_front()

        try:
            import websockets
            start_t = time.monotonic()
            async with websockets.connect(ws_url, close_timeout=3.5) as ws:
                # 1. Grant microphone and camera permissions silently to origin
                try:
                    await ws.send(json.dumps({
                        "id": 1,
                        "method": "Browser.grantPermissions",
                        "params": {
                            "permissions": ["audioCapture", "videoCapture"],
                            "origin": "https://web.whatsapp.com"
                        }
                    }))
                    await asyncio.wait_for(ws.recv(), timeout=1.0)
                except Exception:
                    pass

                # 2. Check if the requested contact is already open in #main header
                header_query_js = "document.querySelector('#main header') ? document.querySelector('#main header').innerText.toLowerCase() : ''"
                await ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate", "params": {"expression": header_query_js, "returnByValue": True}}))
                resp_h = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                current_header = resp_h.get("result", {}).get("result", {}).get("value", "")

                search_target = (contact_name or clean_phone).strip()
                target_lower = search_target.lower()
                already_on_chat = target_lower in current_header or clean_phone in current_header

                # 3. If not already on chat, use WhatsApp Web search box + Enter to switch immediately
                if not already_on_chat:
                    focus_js = """(() => {
                        const input = document.querySelector('input[data-tab="3"]') || document.querySelector('input[placeholder*="Search" i]');
                        if (!input) return null;
                        input.focus();
                        return true;
                    })()"""
                    await ws.send(json.dumps({"id": 3, "method": "Runtime.evaluate", "params": {"expression": focus_js, "returnByValue": True}}))
                    await asyncio.wait_for(ws.recv(), timeout=1.0)

                    # Clear existing search text (Ctrl+A, Backspace)
                    await ws.send(json.dumps({"id": 4, "method": "Input.dispatchKeyEvent", "params": {"type": "keyDown", "modifiers": 2, "windowsVirtualKeyCode": 65}}))
                    await ws.recv()
                    await ws.send(json.dumps({"id": 5, "method": "Input.dispatchKeyEvent", "params": {"type": "keyDown", "windowsVirtualKeyCode": 8}}))
                    await ws.recv()

                    # Insert target text (name preferred, or phone)
                    await ws.send(json.dumps({"id": 6, "method": "Input.insertText", "params": {"text": search_target}}))
                    await ws.recv()
                    await asyncio.sleep(0.35)

                    # Press Enter to select top match
                    await ws.send(json.dumps({"id": 7, "method": "Input.dispatchKeyEvent", "params": {"type": "keyDown", "windowsVirtualKeyCode": 13, "key": "Enter", "code": "Enter"}}))
                    await ws.recv()
                    await ws.send(json.dumps({"id": 8, "method": "Input.dispatchKeyEvent", "params": {"type": "keyUp", "windowsVirtualKeyCode": 13, "key": "Enter", "code": "Enter"}}))
                    await ws.recv()
                    await asyncio.sleep(0.4)

                # 4. Locate and click Voice/Video call button inside #main header
                btn_locate_js = f"""(() => {{
                    const isVideo = {"true" if is_video else "false"};
                    const header = document.querySelector('#main header');
                    if (!header) return null;

                    const btns = Array.from(header.querySelectorAll('button, [role="button"]'));
                    const targetBtn = btns.find(b => {{
                        const aria = (b.getAttribute('aria-label') || b.getAttribute('title') || '').toLowerCase();
                        if (isVideo) {{
                            return aria.includes('video');
                        }} else {{
                            return aria.includes('voice') || aria.includes('audio') || (aria.includes('call') && !aria.includes('video'));
                        }}
                    }});

                    if (!targetBtn) return null;
                    const r = targetBtn.getBoundingClientRect();
                    return {{
                        x: r.x + r.width / 2,
                        y: r.y + r.height / 2,
                        label: targetBtn.getAttribute('aria-label')
                    }};
                }})()"""

                # Poll up to 4s for header button to appear
                button_info = None
                for _ in range(20):
                    await ws.send(json.dumps({"id": 9, "method": "Runtime.evaluate", "params": {"expression": btn_locate_js, "returnByValue": True}}))
                    resp_b = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    button_info = resp_b.get("result", {}).get("result", {}).get("value")
                    if button_info:
                        break
                    await asyncio.sleep(0.2)

                if button_info and "x" in button_info:
                    bx, by = button_info["x"], button_info["y"]
                    # Dispatch trusted CDP mouse click (movement + press + release)
                    await ws.send(json.dumps({"id": 10, "method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": bx, "y": by}}))
                    await ws.recv()
                    await ws.send(json.dumps({"id": 11, "method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": bx, "y": by, "button": "left", "clickCount": 1}}))
                    await ws.recv()
                    await ws.send(json.dumps({"id": 12, "method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": bx, "y": by, "button": "left", "clickCount": 1}}))
                    await ws.recv()

                    # Check for call confirmation modal
                    await asyncio.sleep(0.3)
                    confirm_dialog_js = """(() => {
                        const dialogBtns = Array.from(document.querySelectorAll('div[role="dialog"] button'));
                        for (const db of dialogBtns) {
                            const txt = (db.innerText || db.getAttribute('aria-label') || '').toLowerCase();
                            if (txt.includes('call') || txt.includes('ok') || txt.includes('start')) {
                                db.click();
                                return true;
                            }
                        }
                        return false;
                    })()"""
                    await ws.send(json.dumps({"id": 13, "method": "Runtime.evaluate", "params": {"expression": confirm_dialog_js, "returnByValue": True}}))
                    await asyncio.wait_for(ws.recv(), timeout=1.0)

                    elapsed_total = int((time.monotonic() - start_t) * 1000)
                    return {
                        "status": "success",
                        "delivery": "whatsapp_web_call",
                        "call_type": call_label,
                        "contact": contact_name or clean_phone,
                        "phone": clean_phone,
                        "elapsed_ms": elapsed_total,
                        "summary": f"Calling {contact_name or clean_phone} on WhatsApp Web in Brave."
                    }
                else:
                    return {
                        "status": "partial",
                        "delivery": "whatsapp_web_navigated",
                        "contact": contact_name or clean_phone,
                        "phone": clean_phone,
                        "summary": f"Switched to {contact_name or clean_phone} in WhatsApp Web. Call icon ready in header."
                    }

        except Exception as e:
            logger.warning(f"CDP call execution failed: {e}; falling back to browser navigation.")
            return self._fallback_browser_launch(clean_phone, contact_name, call_label)

    def _fallback_browser_launch(self, phone: str, contact_name: str, call_label: str) -> Dict[str, Any]:
        """Fallback: Open WhatsApp Web chat directly in Brave via OS command."""
        target_url = f"https://web.whatsapp.com/send?phone={phone}"
        if self.brave_path and self.brave_path.exists():
            subprocess.Popen([str(self.brave_path), target_url], close_fds=True)
        else:
            os.system(f'start "" "{target_url}"')

        bring_whatsapp_window_to_front()
        return {
            "status": "success",
            "delivery": "browser_opened",
            "call_type": call_label,
            "contact": contact_name or phone,
            "phone": phone,
            "summary": f"Opened chat for {contact_name or phone} in WhatsApp Web."
        }

    def call(self, phone_number: str, contact_name: str = "", call_type: str = "audio") -> Dict[str, Any]:
        """Main entry point to initiate a call."""
        with self._lock:
            return self.call_via_cdp_sync(phone_number, call_type, contact_name)


# Global singleton
_caller: Optional[WhatsAppWebCaller] = None

def get_web_caller() -> WhatsAppWebCaller:
    global _caller
    if _caller is None:
        _caller = WhatsAppWebCaller()
    return _caller
