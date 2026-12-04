"""
Action discovery, validation, and dispatch — the built-in twin of plugin_loader.

Every actions/*.py that exposes a module-level ``TOOL`` dict is auto-discovered
here, exactly like a drop-in plugin, so main.py never has to hardcode a tool
declaration or a dispatch branch for it. Adding a new bundled action is then the
same one-file operation as writing a plugin: define ``TOOL`` and a handler.

``TOOL`` shape (see actions/open_app.py for a live example):

    TOOL = {
        "name":        "open_app",              # unique, ^[a-zA-Z_][a-zA-Z0-9_]{0,63}$
        "description":  "...",                   # what Gemini reads to route the call
        "parameters":  {"type": "OBJECT", ...}, # Gemini function-declaration schema
        "handler":      open_app,                # the callable to run
    }

The handler is invoked through signature introspection: it receives ``parameters``
plus whichever of ``player`` / ``speak`` / ``response`` / ``session_memory`` it
actually declares — so existing action signatures work unchanged.

Discovery runs once at startup; import errors, validation errors, and name
collisions are logged and the offending file is skipped — they NEVER raise out
of discover_actions() and never abort the scan of the remaining files.
"""
from __future__ import annotations

import importlib.util
import inspect
import re
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_DEFAULT_PARAMS = {"type": "OBJECT", "properties": {}}
_CTX_KEYS = ("player", "speak", "response", "session_memory")


# A tool may declare that the model should NOT be held up waiting for it.
# `behavior` goes to the API with the declaration; `scheduling` decides when the
# eventual result is allowed back into the conversation:
#   WHEN_IDLE  — wait for a gap in the speech (the sane default)
#   SILENT     — record it, do not prompt a reply (the tool already announced)
#   INTERRUPT  — cut in immediately (only when the answer cannot wait)
_BEHAVIORS = ("BLOCKING", "NON_BLOCKING")
_SCHEDULING = ("WHEN_IDLE", "SILENT", "INTERRUPT")


def _opt_upper(value, allowed: tuple[str, ...]) -> Optional[str]:
    v = str(value or "").strip().upper()
    return v if v in allowed else None


def _run_module_init(module, logger: Callable[[str], None]) -> None:
    """Run a discovered action's explicit initializer, if it declares one.

    Actions that need to coordinate with other modules must do so here rather
    than at import time; discovery is the one place that is always safe.
    """
    init = getattr(module, "initialize", None)
    if not callable(init):
        return
    try:
        init()
    except Exception as exc:
        logger(f"Action initializer failed in {getattr(module, '__file__', '?')}: {exc}")
        traceback.print_exc()


@dataclass
class ActionRecord:
    name: str
    description: str = ""
    parameters: dict = field(default_factory=lambda: dict(_DEFAULT_PARAMS))
    handler: Optional[Callable] = None
    file: str = ""
    valid: bool = False
    error: str = ""
    behavior: Optional[str] = None     # None = the API's default (blocking)
    scheduling: Optional[str] = None   # None = the API's default (WHEN_IDLE)


class ActionRegistry:
    def __init__(self, actions: dict[str, ActionRecord], logger: Callable[[str], None]):
        self._actions = actions          # name -> ActionRecord, VALID entries only
        self._builtin_names: set[str] = set(actions.keys())
        self._all_records: list[ActionRecord] = []
        self._logger = logger

    # -- called by main.py at LiveConnectConfig build time --
    def get_tool_declarations(self) -> list[dict]:
        out = []
        for rec in self._actions.values():
            decl = {"name": rec.name, "description": rec.description,
                    "parameters": rec.parameters}
            if rec.behavior:
                decl["behavior"] = rec.behavior
            out.append(decl)
        return out

    def has(self, name: str) -> bool:
        return name in self._actions

    def is_builtin(self, name: str) -> bool:
        return name in self._builtin_names

    def scheduling(self, name: str) -> Optional[str]:
        """How this action's result should re-enter the conversation, if it said."""
        rec = self._actions.get(name)
        return rec.scheduling if rec else None

    def names(self) -> set[str]:
        return set(self._actions.keys())

    def register_action(self, rec: ActionRecord, allow_replace: bool = False) -> bool:
        if not rec.valid:
            return False
        if rec.name in self._builtin_names:
            self._logger(f"Refusing to overwrite built-in action '{rec.name}'.")
            return False
        if not allow_replace and rec.name in self._actions:
            self._logger(f"Refusing duplicate registration for existing action '{rec.name}'.")
            return False
        self._actions[rec.name] = rec
        self._all_records.append(rec)
        return True

    def unregister_action(self, name: str) -> bool:
        if name in self._builtin_names:
            self._logger(f"Cannot unregister built-in core action '{name}'.")
            return False
        rec = self._actions.pop(name, None)
        if rec:
            module_stem = Path(rec.file).stem
            still_used = any(Path(other.file).stem == module_stem for other in self._actions.values())
            if not still_used:
                module_name = f"actions.{module_stem}"
                sys.modules.pop(module_name, None)
            return True
        return False

    def load_action_file(
        self,
        path: Path,
        reserved_names: set[str] | None = None,
        allow_replace: bool = False,
    ) -> list[ActionRecord]:
        path = Path(path)
        module_name = f"actions.{path.stem}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not build import spec for {path}")

        # Preserve previous state for potential rollback
        old_module = sys.modules.get(module_name)
        old_actions = {name: rec for name, rec in self._actions.items() if Path(rec.file).stem == path.stem}

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            if old_module is not None:
                sys.modules[module_name] = old_module
            else:
                sys.modules.pop(module_name, None)
            raise
        _run_module_init(module, self._logger)

        module_tools = []
        if getattr(module, "TOOLS", None) is not None and isinstance(module.TOOLS, list):
            module_tools = module.TOOLS
        elif getattr(module, "TOOL", None) is not None:
            module_tools = [module.TOOL]
        else:
            return []

        loaded = []
        reserved = set(reserved_names or ()) | self._builtin_names
        for t_dict in module_tools:
            rec = _validate(t_dict, path.name)
            if rec.valid and (rec.name in reserved or rec.name in self._builtin_names):
                rec = ActionRecord(name=rec.name, file=path.name,
                                   error=f"Name '{rec.name}' collides with an immutable core tool or reserved name — rejected.")
            elif rec.valid and not allow_replace and rec.name in self._actions:
                rec = ActionRecord(name=rec.name, file=path.name,
                                   error=f"Duplicate registration: action '{rec.name}' is already registered — rejected.")
            self._all_records.append(rec)
            if rec.valid:
                self._actions[rec.name] = rec
                loaded.append(rec)
                self._logger(f"Action hot-loaded: {rec.name} ({path.name})")
            else:
                self._logger(f"Action rejected: {path.name} — {rec.error}")

        if not loaded and old_actions:
            for name, o_rec in old_actions.items():
                self._actions[name] = o_rec
            if old_module is not None:
                sys.modules[module_name] = old_module

        return loaded

    # -- called by main.py from _execute_tool --
    def run(self, name: str, parameters: dict, ctx: dict | None = None) -> str:
        from core.execution_policy import require_owner
        require_owner()
        rec = self._actions.get(name)
        if rec is None or not rec.valid:
            return f"Action '{name}' is not available."
        try:
            return _call_handler(rec.handler, parameters, ctx or {}) or "Done."
        except Exception as e:
            self._logger(f"Action '{name}' crashed during run(): {e}")
            traceback.print_exc()
            return f"Tool '{name}' failed: {e}"


def _call_handler(fn: Callable, parameters: dict, ctx: dict | None = None) -> str:
    """Invoke the handler passing only the context kwargs it actually declares
    (or all of them if it has **kwargs), unpacking dictionary parameters
    when the handler specifies named arguments."""
    ctx = ctx or {}
    sig = inspect.signature(fn)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    kwargs = {}
    for key in _CTX_KEYS:
        if has_var_kw or key in sig.parameters:
            kwargs[key] = ctx.get(key)

    if "parameters" in sig.parameters:
        return fn(parameters=parameters, **kwargs)
    if "params" in sig.parameters:
        return fn(params=parameters, **kwargs)
    if has_var_kw:
        call_kwargs = dict(parameters) if isinstance(parameters, dict) else {"parameters": parameters}
        call_kwargs.update(kwargs)
        return fn(**call_kwargs)

    # Bind every declared non-context parameter. Values come from the tool
    # call first, then from that parameter's declared default. Critically,
    # contextual keys (player/speak/response/session_memory) are excluded so a
    # tool payload can never masquerade as runtime context.
    if isinstance(parameters, dict):
        declared_kwargs = {}
        for p_name, param in sig.parameters.items():
            if p_name in _CTX_KEYS or p_name in ("parameters", "params"):
                continue
            if param.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                  inspect.Parameter.KEYWORD_ONLY):
                continue
            if p_name in parameters:
                declared_kwargs[p_name] = parameters[p_name]
            elif param.default is not inspect.Parameter.empty:
                declared_kwargs[p_name] = param.default
        if declared_kwargs:
            declared_kwargs.update(kwargs)
            return fn(**declared_kwargs)

    # Positional fallback only when nothing could be matched by name/default.
    if sig.parameters:
        return fn(parameters, **kwargs)
    return fn(**kwargs)


def _validate(module_or_tool, filename: str) -> ActionRecord:
    """Returns an ActionRecord; .valid=False + .error set on any problem. Never raises."""
    if isinstance(module_or_tool, dict):
        tool = module_or_tool
    else:
        tool = getattr(module_or_tool, "TOOL", None)
    if not isinstance(tool, dict):
        return ActionRecord(name=Path(filename).stem, file=filename,
                            error="No module-level TOOL dict (not a discoverable action).")

    name = tool.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return ActionRecord(name=str(name or Path(filename).stem), file=filename,
                            error="TOOL['name'] missing or not a valid identifier.")

    description = tool.get("description")
    if not isinstance(description, str) or not description.strip():
        return ActionRecord(name=name, file=filename,
                            error="TOOL['description'] missing or empty.")

    parameters = tool.get("parameters", _DEFAULT_PARAMS)
    if not isinstance(parameters, dict) or parameters.get("type") != "OBJECT":
        return ActionRecord(name=name, file=filename,
                            error="TOOL['parameters'] must be a dict with \"type\": \"OBJECT\".")

    handler = tool.get("handler")
    if not callable(handler):
        return ActionRecord(name=name, file=filename,
                            error="TOOL['handler'] missing or not callable.")

    return ActionRecord(name=name, description=description.strip(), parameters=parameters,
                        handler=handler, file=filename, valid=True, error="",
                        behavior=_opt_upper(tool.get("behavior"), _BEHAVIORS),
                        scheduling=_opt_upper(tool.get("scheduling"), _SCHEDULING))


def discover_actions(actions_dir: Path, reserved_names: set[str] | None = None,
                     logger: Callable[[str], None] = print) -> ActionRegistry:
    """
    Scans actions_dir for *.py files (skips files starting with '_'). A file is
    only treated as an action if it exposes a module-level TOOL dict or TOOLS list;
    files without one (shared helpers, capture-only modules) are silently ignored.
    Import/validation errors and name collisions are logged and the file is
    skipped — they NEVER raise out of this function.
    """
    reserved = reserved_names or set()
    actions_dir.mkdir(parents=True, exist_ok=True)
    valid: dict[str, ActionRecord] = {}
    all_records: list[ActionRecord] = []

    files = sorted(actions_dir.glob("*.py"), key=lambda p: p.name)  # deterministic order
    for path in files:
        if path.name.startswith("_"):
            continue
        try:
            module_name = f"actions.{path.stem}"
            old_module = sys.modules.get(module_name)
            old_path = getattr(old_module, "__file__", None)
            if old_path is not None and Path(old_path).resolve() == path.resolve():
                # Preserve shared module state for actions already imported by
                # the app. Explicit action reloads still use load_action_file.
                module = old_module
            else:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError("could not build import spec")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    if old_module is not None:
                        sys.modules[module_name] = old_module
                    else:
                        sys.modules.pop(module_name, None)
                    raise
            _run_module_init(module, logger)

            module_tools = []
            if getattr(module, "TOOLS", None) is not None and isinstance(module.TOOLS, list):
                module_tools = module.TOOLS
            elif getattr(module, "TOOL", None) is not None:
                module_tools = [module.TOOL]
            else:
                continue   # not an action file — a helper/capture-only module

            for t_dict in module_tools:
                rec = _validate(t_dict, path.name)

                if rec.valid and rec.name in reserved:
                    rec = ActionRecord(name=rec.name, file=path.name,
                                       error=f"Name '{rec.name}' collides with a reserved core tool — rejected.")
                elif rec.valid and rec.name in valid:
                    other = valid[rec.name].file
                    rec = ActionRecord(name=rec.name, file=path.name,
                                       error=f"Name '{rec.name}' already used by action '{other}' — rejected.")

                all_records.append(rec)
                if rec.valid:
                    valid[rec.name] = rec
                    logger(f"Action loaded: {rec.name} ({path.name})")
                else:
                    logger(f"Action rejected: {path.name} — {rec.error}")

        except Exception as e:
            rec = ActionRecord(name=path.stem, file=path.name,
                               error=f"Failed to load: {e}")
            traceback.print_exc()
            all_records.append(rec)
            logger(f"Action rejected: {path.name} — {rec.error}")

    from core.runtime_paths import get_resource_dir
    canonical_actions = get_resource_dir() / "actions"
    if not canonical_actions.is_dir():
        canonical_actions = Path(__file__).resolve().parent.parent / "actions"
    try:
        is_canonical = actions_dir.resolve() == canonical_actions.resolve()
    except Exception:
        is_canonical = False

    registry = ActionRegistry(valid, logger)
    registry._all_records = all_records
    logger(f"Action discovery complete: {len(valid)} active.")
    if is_canonical:
        global _global_registry
        _global_registry = registry
    return registry


_global_registry: ActionRegistry | None = None


def get_action_registry(actions_dir: Path | None = None) -> ActionRegistry:
    """Return the global ActionRegistry, discovering actions from actions_dir if not initialized."""
    global _global_registry
    if _global_registry is None:
        if actions_dir is None:
            from core.runtime_paths import get_resource_dir
            actions_dir = get_resource_dir() / "actions"
            if not actions_dir.is_dir():
                actions_dir = Path(__file__).resolve().parent.parent / "actions"
        _global_registry = discover_actions(actions_dir, logger=lambda _: None)
    return _global_registry


def execute_tool(name: str, parameters: dict, ctx: dict | None = None) -> str:
    """Convenience top-level execution helper for any discovered action."""
    return get_action_registry().run(name, parameters, ctx)
