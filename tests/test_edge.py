import json
from dataclasses import asdict

import pytest

from logipair.edge import EdgeDetector, EdgeSettings
from logipair.storage import atomic_write_json


def test_ctrl_requires_motion_into_edge_and_fires_once_until_release():
    detector = EdgeDetector(cooldown_seconds=0)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=1)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=2)
    assert detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=3)
    assert not detector.sample(ctrl_down=True, gesture_valid=False, at_edge=True, now=4)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=5)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=6)
    assert not detector.sample(ctrl_down=False, gesture_valid=False, at_edge=True, now=7)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=8)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=9)
    assert detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=10)


def test_drag_or_extra_modifier_clears_arming():
    detector = EdgeDetector()
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=1)
    assert not detector.sample(ctrl_down=True, gesture_valid=False, at_edge=True, now=2)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=3)


def test_cooldown_requires_moving_away_and_reentering():
    detector = EdgeDetector(cooldown_seconds=1)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=1)
    assert detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=1.1)
    assert not detector.sample(ctrl_down=False, gesture_valid=False, at_edge=True, now=1.2)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=1.3)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=1.4)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=3)
    assert not detector.sample(ctrl_down=True, gesture_valid=True, at_edge=False, now=4)
    assert detector.sample(ctrl_down=True, gesture_valid=True, at_edge=True, now=5)


def test_settings_are_opt_in_and_persist_side_and_channel(tmp_path):
    path = tmp_path / "edge-switch.json"
    assert EdgeSettings.load(path) == EdgeSettings()
    settings = EdgeSettings(enabled=True, side="left", channel=3)
    atomic_write_json(path, asdict(settings))
    assert EdgeSettings.load(path) == settings


@pytest.mark.parametrize("payload", [
    {"enabled": True},
    {"enabled": True, "side": "top", "channel": 2},
    {"enabled": True, "channel": True},
    {"enabled": True, "channel": 4},
    [],
])
def test_invalid_saved_settings_leave_feature_disabled(tmp_path, payload):
    path = tmp_path / "edge-switch.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert EdgeSettings.load(path) == EdgeSettings()
