"""HandController lifecycle: sensitivity applies in-mode, validates before
mutating, stop() clears keyboard visibility, start() fast-path/restart."""
import pytest

from core.gesture.controller import HandController
from core.gesture.gesture_state import InteractionMode


class _StubTracker:
    def __init__(self, state="ACTIVE"):
        self.state = state
        self.error = ""
        self.started_with = None

    def start(self, *args):
        self.started_with = args
        self.state = "ACTIVE"

    def stop(self):
        self.state = "OFF"

    def wait_active(self, timeout):
        return self.state == "ACTIVE"


def test_set_mode_same_mode_applies_sensitivity():
    controller = HandController()
    controller.set_mode("KEYBOARD", sensitivity=1.0)
    assert controller.keyboard.config.press == pytest.approx(0.2)
    controller.set_mode("KEYBOARD", sensitivity=2.0)
    assert controller.keyboard.config.press == pytest.approx(0.1)
    assert controller.mode == InteractionMode.KEYBOARD


def test_set_mode_invalid_sensitivity_raises_without_mutation():
    controller = HandController()
    controller.set_mode("NAVIGATION")
    with pytest.raises(ValueError):
        controller.set_mode("KEYBOARD", sensitivity=0)
    assert controller.mode == InteractionMode.NAVIGATION
    assert controller.keyboard_visible is False


def test_start_invalid_sensitivity_raises_without_mutation():
    controller = HandController()
    with pytest.raises(ValueError):
        controller.start("model.task", "NAVIGATION", sensitivity=0)
    assert controller.mode == InteractionMode.DISABLED
    assert controller.tracker.state == "OFF"


def test_stop_clears_keyboard_visible():
    controller = HandController()
    controller.set_mode("KEYBOARD")
    assert controller.keyboard_visible is True
    controller.stop()
    assert controller.keyboard_visible is False


def test_start_fast_path_applies_mode_and_sensitivity_without_restart():
    controller = HandController()
    stub = _StubTracker()
    controller.tracker = stub
    controller.mode = InteractionMode.NAVIGATION
    controller.last_start = ("model.task", "NAVIGATION", 0, 24, True, 0.65, 1.0)
    controller.start("model.task", "KEYBOARD", device=0, fps=24, mirror=True,
                     confidence=0.65, sensitivity=2.0, timeout=0)
    assert stub.started_with is None
    assert controller.mode == InteractionMode.KEYBOARD
    assert controller.keyboard.config.press == pytest.approx(0.1)


def test_start_restarts_when_tracker_params_change():
    controller = HandController()
    stub = _StubTracker()
    controller.tracker = stub
    controller.mode = InteractionMode.NAVIGATION
    controller.last_start = ("model.task", "NAVIGATION", 0, 24, True, 0.65, 1.0)
    controller.start("model.task", "NAVIGATION", device=0, fps=30, mirror=True,
                     confidence=0.65, sensitivity=1.0, timeout=0)
    assert stub.started_with is not None
    assert stub.started_with[2] == 30  # fps
