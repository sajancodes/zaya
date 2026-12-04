import importlib.util
import sys

from core.action_loader import discover_actions


def test_discovery_preserves_state_in_already_imported_action(tmp_path, monkeypatch):
    name = 'actions.test_discovery_fixture'
    path = tmp_path / 'test_discovery_fixture.py'
    path.write_text(
        'def handler(parameters):\n'
        '    return "fresh"\n'
        'TOOL = {"name": "discovery_fixture", "description": "Test", '
        '"parameters": {"type": "OBJECT", "properties": {}}, "handler": handler}\n'
    )
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setitem(module.TOOL, 'handler', lambda parameters: 'shared')

    registry = discover_actions(tmp_path, logger=lambda _: None)

    assert sys.modules[name] is module
    assert registry.run('discovery_fixture', {}) == 'shared'
