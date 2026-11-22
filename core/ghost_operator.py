"""Ghost Operator UI Automation Engine.
Created and developed by Sajan Rai for Zaya.

Provides autonomous mouse, keyboard, window, and closed-loop visual UI driving
for complex end-to-end Windows desktop workflows.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import random
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from core.tool_result import ToolResult

# Mouse event constants
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class GhostOperatorEngine:
    """Core operating-system primitive driver for UI automation."""

    def __init__(self):
        self._is_win32 = sys.platform == "win32"

    def get_cursor_pos(self) -> Tuple[int, int]:
        """Returns the current cursor coordinates (x, y)."""
        if not self._is_win32:
            return (0, 0)
        try:
            pt = POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            return (pt.x, pt.y)
        except Exception:
            return (0, 0)

    def set_cursor_pos(self, x: int, y: int) -> bool:
        """Positions cursor instantly at (x, y)."""
        if not self._is_win32:
            return False
        try:
            return bool(ctypes.windll.user32.SetCursorPos(int(x), int(y)))
        except Exception:
            return False

    def get_display_metrics(self) -> Dict[str, Any]:
        """Returns virtual screen dimensions, offsets, and High-DPI scale factor."""
        if not self._is_win32:
            return {
                "width": 1920,
                "height": 1080,
                "virtual_left": 0,
                "virtual_top": 0,
                "virtual_width": 1920,
                "virtual_height": 1080,
                "dpi": 96,
                "scale_factor": 1.0,
            }
        try:
            user32 = ctypes.windll.user32
            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            vx = user32.GetSystemMetrics(76)
            vy = user32.GetSystemMetrics(77)
            vw = user32.GetSystemMetrics(78)
            vh = user32.GetSystemMetrics(79)

            dpi = 96
            if hasattr(user32, "GetDpiForSystem"):
                try:
                    dpi = user32.GetDpiForSystem() or 96
                except Exception:
                    dpi = 96

            return {
                "width": sw or 1920,
                "height": sh or 1080,
                "virtual_left": vx or 0,
                "virtual_top": vy or 0,
                "virtual_width": vw or sw or 1920,
                "virtual_height": vh or sh or 1080,
                "dpi": dpi,
                "scale_factor": round(dpi / 96.0, 2),
            }
        except Exception:
            return {
                "width": 1920,
                "height": 1080,
                "virtual_left": 0,
                "virtual_top": 0,
                "virtual_width": 1920,
                "virtual_height": 1080,
                "dpi": 96,
                "scale_factor": 1.0,
            }

    def map_vision_coordinate(self, norm_x: float, norm_y: float) -> Tuple[int, int]:
        """Maps normalized 0-1000 vision coordinates to physical pixel coordinates."""
        metrics = self.get_display_metrics()
        vx = metrics["virtual_left"]
        vy = metrics["virtual_top"]
        vw = metrics["virtual_width"]
        vh = metrics["virtual_height"]

        # Clamp 0-1000
        nx = max(0.0, min(1000.0, float(norm_x)))
        ny = max(0.0, min(1000.0, float(norm_y)))

        px = int(round(vx + (nx / 1000.0) * (vw - 1)))
        py = int(round(vy + (ny / 1000.0) * (vh - 1)))
        return px, py

    @staticmethod
    def generate_bezier_trajectory(
        start: Tuple[int, int], end: Tuple[int, int], steps: int = 15
    ) -> List[Tuple[int, int]]:
        """Generates a human-like cubic Bezier trajectory with cosine easing."""
        x0, y0 = start
        x3, y3 = end
        dx = x3 - x0
        dy = y3 - y0
        dist = math.hypot(dx, dy)

        if dist < 4 or steps <= 1:
            return [end]

        # Perpendicular unit vector for organic hand curvature
        nx = -dy / dist
        ny = dx / dist
        deviation = min(45.0, dist * 0.18)
        dev1 = (random.random() - 0.5) * deviation
        dev2 = (random.random() - 0.5) * deviation

        p1 = (x0 + dx * 0.25 + nx * dev1, y0 + dy * 0.25 + ny * dev1)
        p2 = (x0 + dx * 0.75 + nx * dev2, y0 + dy * 0.75 + ny * dev2)

        trajectory: List[Tuple[int, int]] = []
        for i in range(1, steps + 1):
            t = i / float(steps)
            # Cosine ease-in-out
            u = (1.0 - math.cos(t * math.pi)) / 2.0

            bx = (1 - u) ** 3 * x0 + 3 * (1 - u) ** 2 * u * p1[0] + 3 * (1 - u) * u ** 2 * p2[0] + u ** 3 * x3
            by = (1 - u) ** 3 * y0 + 3 * (1 - u) ** 2 * u * p1[1] + 3 * (1 - u) * u ** 2 * p2[1] + u ** 3 * y3

            # Tiny micro-jitter only on intermediate steps
            jitter_x = (random.random() - 0.5) * 0.5 if i < steps else 0.0
            jitter_y = (random.random() - 0.5) * 0.5 if i < steps else 0.0

            trajectory.append((int(round(bx + jitter_x)), int(round(by + jitter_y))))
        return trajectory

    def move_cursor(
        self, x: int, y: int, smooth: bool = False, steps: int = 12, bezier: bool = True
    ) -> bool:
        """Moves cursor to (x, y) with optional smooth Bezier interpolation."""
        if not self._is_win32:
            return False
        if not smooth or steps <= 1:
            return self.set_cursor_pos(x, y)

        cur_x, cur_y = self.get_cursor_pos()
        if bezier:
            trajectory = self.generate_bezier_trajectory((cur_x, cur_y), (x, y), steps=steps)
            for pt_x, pt_y in trajectory:
                self.set_cursor_pos(pt_x, pt_y)
                time.sleep(0.004)
        else:
            for i in range(1, steps + 1):
                t = i / steps
                interp_x = int(cur_x + (x - cur_x) * t)
                interp_y = int(cur_y + (y - cur_y) * t)
                self.set_cursor_pos(interp_x, interp_y)
                time.sleep(0.005)

        return self.set_cursor_pos(x, y)

    def click(
        self,
        button: str = "left",
        double: bool = False,
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> bool:
        """Performs mouse click or double-click at target coordinates or current position."""
        if not self._is_win32:
            return False

        if x is not None and y is not None:
            self.move_cursor(x, y)
            time.sleep(0.02)

        btn = button.lower().strip()
        down_flag = MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_LEFTUP

        if btn == "right":
            down_flag = MOUSEEVENTF_RIGHTDOWN
            up_flag = MOUSEEVENTF_RIGHTUP
        elif btn == "middle":
            down_flag = MOUSEEVENTF_MIDDLEDOWN
            up_flag = MOUSEEVENTF_MIDDLEUP

        try:
            ctypes.windll.user32.mouse_event(down_flag, 0, 0, 0, 0)
            time.sleep(0.01)
            ctypes.windll.user32.mouse_event(up_flag, 0, 0, 0, 0)

            if double and btn == "left":
                time.sleep(0.06)
                ctypes.windll.user32.mouse_event(down_flag, 0, 0, 0, 0)
                time.sleep(0.01)
                ctypes.windll.user32.mouse_event(up_flag, 0, 0, 0, 0)
            return True
        except Exception:
            return False

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int, steps: int = 12) -> bool:
        """Clicks down at (from_x, from_y) and smoothly drags to (to_x, to_y)."""
        if not self._is_win32:
            return False
        try:
            self.move_cursor(from_x, from_y)
            time.sleep(0.03)
            ctypes.windll.user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.02)
            self.move_cursor(to_x, to_y, smooth=True, steps=steps)
            time.sleep(0.02)
            ctypes.windll.user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            return True
        except Exception:
            return False

    def scroll(self, clicks: int, x: Optional[int] = None, y: Optional[int] = None) -> bool:
        """Scrolls the mouse wheel (positive = up, negative = down)."""
        if not self._is_win32:
            return False
        if x is not None and y is not None:
            self.move_cursor(x, y)
            time.sleep(0.01)
        try:
            # 120 units per notch
            wheel_delta = int(clicks * 120)
            ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, wheel_delta, 0)
            return True
        except Exception:
            return False

    def get_active_window(self) -> Dict[str, Any]:
        """Returns details about the currently active foreground window."""
        if not self._is_win32:
            return {"title": "Unsupported Platform", "hwnd": 0, "rect": {}}
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            buf = ctypes.create_unicode_buffer(512)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
            title = buf.value

            rect = RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))

            return {
                "hwnd": hwnd,
                "title": title,
                "rect": {
                    "left": rect.left,
                    "top": rect.top,
                    "right": rect.right,
                    "bottom": rect.bottom,
                    "width": max(0, rect.right - rect.left),
                    "height": max(0, rect.bottom - rect.top),
                },
            }
        except Exception as e:
            return {"hwnd": 0, "title": "", "error": str(e), "rect": {}}

    def focus_window_by_title(self, title_query: str) -> bool:
        """Finds and activates a window matching title_query substring."""
        if not self._is_win32:
            return False

        found_hwnd = 0
        q = title_query.lower().strip()

        def enum_cb(hwnd, _lparam):
            nonlocal found_hwnd
            if ctypes.windll.user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(512)
                ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
                if q in buf.value.lower():
                    found_hwnd = hwnd
                    return False  # stop enumeration
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        try:
            ctypes.windll.user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
            if found_hwnd:
                ctypes.windll.user32.ShowWindow(found_hwnd, 9)  # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(found_hwnd)
                return True
        except Exception:
            pass
        return False

    def resolve_step_coordinates(self, step: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
        """Resolves target pixel coordinates from step dict, handling both pixel coordinates
        and normalized 0-1000 vision coordinates / bounding boxes."""
        coords = step.get("coordinates") or step.get("box") or step.get("bbox")
        if coords and isinstance(coords, (list, tuple)) and len(coords) == 4:
            # [ymin, xmin, ymax, xmax] from vision perception / robotics_screen_monitor
            ymin, xmin, ymax, xmax = coords
            center_x = (xmin + xmax) / 2.0
            center_y = (ymin + ymax) / 2.0
            return self.map_vision_coordinate(center_x, center_y)

        norm_x = step.get("normalized_x", step.get("norm_x"))
        norm_y = step.get("normalized_y", step.get("norm_y"))
        if norm_x is not None and norm_y is not None:
            return self.map_vision_coordinate(norm_x, norm_y)

        raw_x = step.get("x")
        raw_y = step.get("y")
        if raw_x is None or raw_y is None:
            return None, None

        try:
            fx = float(raw_x)
            fy = float(raw_y)
        except (ValueError, TypeError):
            return None, None

        # Check explicit normalized flag
        if step.get("normalized", False) or step.get("is_normalized", False):
            return self.map_vision_coordinate(fx, fy)

        # 0.0-1.0 float normalization auto-detection
        if 0.0 < fx <= 1.0 and 0.0 < fy <= 1.0:
            return self.map_vision_coordinate(fx * 1000.0, fy * 1000.0)

        return int(round(fx)), int(round(fy))

    def execute_workflow(self, steps: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Executes a multi-step UI automation sequence with safety bounds."""
        logs = []
        executed_count = 0

        for i, step in enumerate(steps):
            action_type = str(step.get("action") or "").lower().strip()
            logs.append(f"Step {i+1}: {action_type}")

            if action_type in ("click", "double_click", "right_click"):
                x, y = self.resolve_step_coordinates(step)
                btn = step.get("button", "right" if action_type == "right_click" else "left")
                double = (action_type == "double_click")
                ok = self.click(button=btn, double=double, x=x, y=y)
                if not ok:
                    return {"status": "failed", "step": i + 1, "error": f"{action_type} failed at {x}, {y}", "logs": logs}

            elif action_type == "move":
                x, y = self.resolve_step_coordinates(step)
                if x is not None and y is not None:
                    smooth = bool(step.get("smooth", False))
                    self.move_cursor(x, y, smooth=smooth)

            elif action_type == "drag":
                from_coords = step.get("from_coordinates") or step.get("from_box")
                if from_coords and len(from_coords) == 4:
                    from_x, from_y = self.map_vision_coordinate((from_coords[1] + from_coords[3]) / 2.0, (from_coords[0] + from_coords[2]) / 2.0)
                else:
                    fn_x = step.get("from_norm_x", step.get("from_normalized_x"))
                    fn_y = step.get("from_norm_y", step.get("from_normalized_y"))
                    if fn_x is not None and fn_y is not None:
                        from_x, from_y = self.map_vision_coordinate(fn_x, fn_y)
                    else:
                        from_x = int(step.get("from_x", 0))
                        from_y = int(step.get("from_y", 0))

                to_coords = step.get("to_coordinates") or step.get("to_box")
                if to_coords and len(to_coords) == 4:
                    to_x, to_y = self.map_vision_coordinate((to_coords[1] + to_coords[3]) / 2.0, (to_coords[0] + to_coords[2]) / 2.0)
                else:
                    tn_x = step.get("to_norm_x", step.get("to_normalized_x"))
                    tn_y = step.get("to_norm_y", step.get("to_normalized_y"))
                    if tn_x is not None and tn_y is not None:
                        to_x, to_y = self.map_vision_coordinate(tn_x, tn_y)
                    else:
                        to_x = int(step.get("to_x", 0))
                        to_y = int(step.get("to_y", 0))

                ok = self.drag(from_x, from_y, to_x, to_y)
                if not ok:
                    return {"status": "failed", "step": i + 1, "error": f"Drag failed to {to_x}, {to_y}", "logs": logs}

            elif action_type == "scroll":
                clicks = int(step.get("clicks", -3))
                x, y = self.resolve_step_coordinates(step)
                self.scroll(clicks, x=x, y=y)

            elif action_type == "type":
                text = str(step.get("text") or "")
                from actions.ghost_keyboard import inject_text
                ok = inject_text(text)
                if not ok:
                    return {"status": "failed", "step": i + 1, "error": "Typing injection failed", "logs": logs}

            elif action_type == "hotkey":
                hk = str(step.get("hotkey") or "")
                from actions.ghost_keyboard import send_hotkey
                ok = send_hotkey(hk)
                if not ok:
                    return {"status": "failed", "step": i + 1, "error": f"Hotkey {hk} failed", "logs": logs}

            elif action_type == "focus_window":
                title = str(step.get("title") or "")
                ok = self.focus_window_by_title(title)
                logs.append(f"Focus window '{title}': {'success' if ok else 'not found'}")

            elif action_type == "wait":
                ms = max(0, min(10000, int(step.get("ms", 200))))
                time.sleep(ms / 1000.0)

            elif action_type == "inspect_region":
                reg = step.get("region")
                from actions.screen_peeler import extract_text_from_region
                text = extract_text_from_region(reg)
                logs.append(f"Read region text: {text[:80]}...")

            else:
                return {"status": "failed", "step": i + 1, "error": f"Unknown action '{action_type}'", "logs": logs}

            executed_count += 1
            # Brief pause between sequential steps
            time.sleep(0.04)

        return {
            "status": "success",
            "steps_executed": executed_count,
            "logs": logs,
        }


# Global singleton
_operator: Optional[GhostOperatorEngine] = None


def get_ghost_operator() -> GhostOperatorEngine:
    global _operator
    if _operator is None:
        _operator = GhostOperatorEngine()
    return _operator
