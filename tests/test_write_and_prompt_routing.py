"""Tests for writing, typing, and prompt crafting routing & behavior."""
import pytest
from core.tools.routing import ToolRouter
from actions.computer_settings import TOOL as COMPUTER_SETTINGS_TOOL
from actions.terminal_exec import TOOL as TERMINAL_EXEC_TOOL


def test_write_command_routes_to_computer_tools():
    router = ToolRouter()
    declarations = [
        {"name": "computer_settings", "description": "typing text on screen, computer controls"},
        {"name": "terminal_exec", "description": "run shell commands in terminal"},
        {"name": "file_controller", "description": "file operations, read and list files"},
    ]
    
    # User asking to write a command in the terminal
    routed = router.route("The terminal opened just write pip install -r requirements.txt", declarations)
    names = [d["name"] for d in routed.declarations]
    assert "computer_settings" in names


def test_write_prompt_routes_to_computer_tools():
    router = ToolRouter()
    declarations = [
        {"name": "computer_settings", "description": "typing text on screen, computer controls"},
        {"name": "web_search", "description": "search the web"},
    ]
    
    routed = router.route("write a prompt to ask how can I stream my mobile through Wi-Fi in OBS Studio", declarations)
    names = [d["name"] for d in routed.declarations]
    assert "computer_settings" in names


def test_terminal_exec_description_advises_typing_for_write_commands():
    desc = TERMINAL_EXEC_TOOL["description"]
    assert "write" in desc.lower() or "type" in desc.lower()
    assert "computer_settings" in desc or "typing" in desc


def test_prompt_txt_contains_strict_write_and_prompt_rules():
    from main import PROMPT_PATH
    prompt_content = PROMPT_PATH.read_text(encoding="utf-8")
    assert "TYPING, WRITING & PROMPT CRAFTING — STRICT OWNER RULES" in prompt_content
    assert "JUST WRITE, NO OVERSMART WORK" in prompt_content
    assert "OPTIMIZE TO THE BEST PROMPT" in prompt_content
