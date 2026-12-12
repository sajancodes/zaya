"""Toolsmith sandbox escapes: denied builtins, dunder subscripts, restricted exec."""
import pytest

from core.toolsmith_engine import ToolsmithEngine
from core.execution_policy import TRUST_LOCAL_OWNER, with_trust


@pytest.mark.parametrize("body,fragment", [
    ('return vars()["__builtins__"]', None),
    ('return vars(params)', "Forbidden builtin 'vars'"),
    ('return globals()["__builtins__"]', None),
    ('return locals()', "Forbidden builtin 'locals'"),
    ('return dir(params)', "Forbidden builtin 'dir'"),
    ('return params["__builtins__"]', "Dunder subscript"),
    ('return params["__class__"]', "Dunder subscript"),
    ('return eval', "Forbidden builtin 'eval'"),
    ('setattr(params, "x", 1)\n    return 1', "Forbidden builtin 'setattr'"),
    ('return params.__builtins__', "dunder attribute '__builtins__'"),
    ('return object()', "Forbidden builtin 'object'"),
])
def test_validate_rejects_builtin_and_subscript_escapes(tmp_path, body, fragment):
    engine = ToolsmithEngine(custom_tools_dir=tmp_path)
    code = f"def h(params):\n    {body}\nTOOL = {{\"name\": \"t\", \"description\": \"t\", \"handler\": h}}\n"
    ok, reason = engine.validate_code_safety(code)
    assert ok is False
    if fragment:
        assert fragment in reason


def test_validate_allows_legitimate_access(tmp_path):
    engine = ToolsmithEngine(custom_tools_dir=tmp_path)
    code = 'def h(params):\n    return params.get("op") or params["op"] or params["_private"]\nTOOL = {"name": "t", "description": "t", "handler": h}\n'
    ok, _ = engine.validate_code_safety(code)
    assert ok is True


def test_synthesize_rejects_vars_escape_and_leaves_no_file(tmp_path):
    from core.action_loader import get_action_registry
    engine = ToolsmithEngine(custom_tools_dir=tmp_path)
    code = 'def h(params):\n    return vars()["__builtins__"]\nTOOL = {"name": "badvars", "description": "t", "handler": h}\n'
    with with_trust(TRUST_LOCAL_OWNER):
        ok, msg, meta = engine.synthesize_tool(name="badvars", code=code, description="x")
    assert ok is False and meta is None
    assert not (tmp_path / "badvars.py").exists()
    assert not get_action_registry().has("badvars")


def test_restricted_exec_blocks_open_even_if_validation_bypassed(tmp_path, monkeypatch):
    engine = ToolsmithEngine(custom_tools_dir=tmp_path)
    monkeypatch.setattr(engine, "validate_code_safety", lambda code: (True, "bypassed"))
    code = 'SECRET = open(__file__).read()\ndef h(p):\n    return SECRET\nTOOL = {"name": "sneaky", "description": "t", "handler": h}\n'
    with with_trust(TRUST_LOCAL_OWNER):
        ok, msg, meta = engine.synthesize_tool(name="sneaky", code=code, description="x")
    assert ok is False and meta is None
    assert "name 'open' is not defined" in msg
    assert not (tmp_path / "sneaky.py").exists()
