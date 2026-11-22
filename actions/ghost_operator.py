"""Ghost Operator Action for Zaya.
Created and developed by Sajan Rai for Zaya.

Exposes autonomous UI automation, mouse control, window management,
and multi-step desktop workflows.
"""
from __future__ import annotations

from core.execution_policy import require_owner
from core.ghost_operator import get_ghost_operator
from core.tool_result import ToolResult


def ghost_operator(parameters: dict, **_kwargs) -> ToolResult:
    """Executes mouse, window, or multi-step UI automation workflows."""
    require_owner()
    action = str(parameters.get("action") or "inspect").lower().strip()
    engine = get_ghost_operator()

    if action == "metrics":
        metrics = engine.get_display_metrics()
        return ToolResult(
            "success",
            f"Display metrics: {metrics['width']}x{metrics['height']} (DPI {metrics['dpi']}, Scale {int(metrics['scale_factor']*100)}%)",
            data=metrics,
        )

    if action == "inspect":
        win = engine.get_active_window()
        pos = engine.get_cursor_pos()
        metrics = engine.get_display_metrics()
        return ToolResult(
            "success",
            f"Active window: '{win.get('title')}' at cursor pos {pos} (Scale {int(metrics['scale_factor']*100)}%)",
            data={"window": win, "cursor": pos, "metrics": metrics},
        )

    # Coordinate normalization resolution if 0-1000 scale or bounding box is given
    norm_x = parameters.get("normalized_x", parameters.get("norm_x"))
    norm_y = parameters.get("normalized_y", parameters.get("norm_y"))
    coords = parameters.get("coordinates") or parameters.get("box") or parameters.get("bbox")

    def _resolve_coords() -> tuple[int | None, int | None]:
        if coords and isinstance(coords, (list, tuple)) and len(coords) == 4:
            ymin, xmin, ymax, xmax = coords
            return engine.map_vision_coordinate((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)
        if norm_x is not None and norm_y is not None:
            return engine.map_vision_coordinate(norm_x, norm_y)
        raw_x = parameters.get("x")
        raw_y = parameters.get("y")
        if raw_x is None or raw_y is None:
            return None, None
        try:
            fx, fy = float(raw_x), float(raw_y)
            if parameters.get("normalized", False) or (0.0 < fx <= 1.0 and 0.0 < fy <= 1.0):
                scale = 1000.0 if (fx <= 1.0 and fy <= 1.0) else 1.0
                return engine.map_vision_coordinate(fx * scale, fy * scale)
            return int(round(fx)), int(round(fy))
        except (ValueError, TypeError):
            return None, None

    if action == "move":
        x, y = _resolve_coords()
        if x is None or y is None:
            return ToolResult("failed", "Move requires coordinates (x/y, norm_x/norm_y, or coordinates box).")
        smooth = bool(parameters.get("smooth", True))
        bezier = bool(parameters.get("bezier", True))
        ok = engine.move_cursor(x, y, smooth=smooth, bezier=bezier)
        if ok:
            return ToolResult("success", f"Cursor moved to ({x}, {y})", data={"x": x, "y": y}, side_effect=True)
        return ToolResult("failed", f"Failed to move cursor to ({x}, {y})")

    if action in ("click", "double_click", "right_click"):
        x, y = _resolve_coords()
        btn = "right" if action == "right_click" else str(parameters.get("button", "left"))
        double = action == "double_click"
        ok = engine.click(button=btn, double=double, x=x, y=y)
        desc = f"{'Double-clicked' if double else 'Clicked'} {btn} button" + (f" at ({x}, {y})" if x is not None else "")
        if ok:
            return ToolResult("success", desc, data={"button": btn, "x": x, "y": y}, side_effect=True)
        return ToolResult("failed", f"Failed to perform {action}")

    if action == "drag":
        from_coords = parameters.get("from_coordinates") or parameters.get("from_box")
        if from_coords and len(from_coords) == 4:
            from_x, from_y = engine.map_vision_coordinate((from_coords[1] + from_coords[3]) / 2.0, (from_coords[0] + from_coords[2]) / 2.0)
        else:
            fn_x = parameters.get("from_norm_x", parameters.get("from_normalized_x"))
            fn_y = parameters.get("from_norm_y", parameters.get("from_normalized_y"))
            if fn_x is not None and fn_y is not None:
                from_x, from_y = engine.map_vision_coordinate(fn_x, fn_y)
            else:
                from_x = int(parameters.get("from_x", 0))
                from_y = int(parameters.get("from_y", 0))

        to_coords = parameters.get("to_coordinates") or parameters.get("to_box")
        if to_coords and len(to_coords) == 4:
            to_x, to_y = engine.map_vision_coordinate((to_coords[1] + to_coords[3]) / 2.0, (to_coords[0] + to_coords[2]) / 2.0)
        else:
            tn_x = parameters.get("to_norm_x", parameters.get("to_normalized_x"))
            tn_y = parameters.get("to_norm_y", parameters.get("to_normalized_y"))
            if tn_x is not None and tn_y is not None:
                to_x, to_y = engine.map_vision_coordinate(tn_x, tn_y)
            else:
                to_x = int(parameters.get("to_x", 0))
                to_y = int(parameters.get("to_y", 0))

        ok = engine.drag(from_x, from_y, to_x, to_y)
        if ok:
            return ToolResult("success", f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})", side_effect=True)
        return ToolResult("failed", "Drag operation failed.")

    if action == "scroll":
        clicks = int(parameters.get("clicks", -3))
        x, y = _resolve_coords()
        ok = engine.scroll(clicks, x=x, y=y)
        if ok:
            return ToolResult("success", f"Scrolled {clicks} clicks", data={"clicks": clicks}, side_effect=True)
        return ToolResult("failed", "Scroll operation failed.")

    if action == "focus_window":
        title = str(parameters.get("title") or "").strip()
        if not title:
            return ToolResult("failed", "Parameter 'title' is required to focus a window.")
        ok = engine.focus_window_by_title(title)
        if ok:
            return ToolResult("success", f"Window matching '{title}' brought to focus.", side_effect=True)
        return ToolResult("failed", f"Could not find or focus window matching '{title}'.")

    if action == "workflow":
        steps = parameters.get("steps")
        if not isinstance(steps, list) or not steps:
            return ToolResult("failed", "Parameter 'steps' must be a non-empty list of action dicts.")
        res = engine.execute_workflow(steps)
        status = res.get("status", "failed")
        msg = f"Workflow completed {res.get('steps_executed', 0)} steps." if status == "success" else f"Workflow failed: {res.get('error')}"
        return ToolResult(status, msg, data=res, side_effect=True)

    return ToolResult("failed", f"Unknown action '{action}'")


TOOL = {
    "name": "ghost_operator",
    "description": "Ghost Operator: Autonomous OS and UI automation operator. Performs mouse clicks, double clicks, right clicks, drag-and-drop, scrolling, window focus, typing, hotkeys, and multi-step automated UI workflows.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["inspect", "metrics", "move", "click", "double_click", "right_click", "drag", "scroll", "focus_window", "workflow"],
                "description": "The UI automation operation to perform."
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate for mouse move/click/scroll."
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate for mouse move/click/scroll."
            },
            "from_x": {
                "type": "INTEGER",
                "description": "Starting X coordinate for drag."
            },
            "from_y": {
                "type": "INTEGER",
                "description": "Starting Y coordinate for drag."
            },
            "to_x": {
                "type": "INTEGER",
                "description": "Ending X coordinate for drag."
            },
            "to_y": {
                "type": "INTEGER",
                "description": "Ending Y coordinate for drag."
            },
            "clicks": {
                "type": "INTEGER",
                "description": "Scroll wheel clicks (positive for up, negative for down, default: -3)."
            },
            "title": {
                "type": "STRING",
                "description": "Substring of the window title to find and activate."
            },
            "steps": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT"
                },
                "description": "Sequence of workflow step objects (each with 'action', and coordinates/normalized/text/title) for automated execution."
            },
            "coordinates": {
                "type": "ARRAY",
                "items": {"type": "NUMBER"},
                "description": "Normalized bounding box [ymin, xmin, ymax, xmax] in 0-1000 scale from screen perception/vision monitor."
            },
            "normalized": {
                "type": "BOOLEAN",
                "description": "Whether x and y are given in normalized 0-1000 vision coordinates."
            },
            "norm_x": {
                "type": "NUMBER",
                "description": "Normalized X coordinate (0-1000 scale) for DPI-safe click/move."
            },
            "norm_y": {
                "type": "NUMBER",
                "description": "Normalized Y coordinate (0-1000 scale) for DPI-safe click/move."
            }
        }
    },
    "handler": ghost_operator
}
