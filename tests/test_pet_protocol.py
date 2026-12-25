from __future__ import annotations

import json

from windows.pet_protocol import (
    PetAction,
    PetEventMapper,
    PetStatus,
    ScreenTarget,
    screen_target_to_gaze,
)


def test_classic_status_event_is_renderer_neutral():
    event = PetEventMapper().status(PetStatus.WORKING, session_id="task-42")
    assert event["version"] == 1
    assert event["kind"] == "status"
    assert event["status"] == "working"
    assert event["session_id"] == "task-42"
    json.dumps(event)


def test_action_only_forwards_safe_fields_and_physical_target():
    event = PetEventMapper().action(
        PetAction.TYPE,
        target=ScreenTarget(-1920, 350, "monitor-left"),
        session_id="task-1",
    )
    assert event["action"] == "type"
    assert event["target"] == {
        "x": -1920,
        "y": 350,
        "space": "physical_screen",
        "monitor_id": "monitor-left",
    }
    assert "text" not in event
    assert "key" not in event
    assert "clipboard" not in event


def test_unknown_status_and_action_are_safely_normalized():
    mapper = PetEventMapper()
    assert mapper.status("unexpected")["status"] == "idle"
    assert mapper.action("send_password")["action"] == "unknown"


def test_gaze_mapping_handles_negative_monitor_origin_and_clamps():
    rect = (-1920, 0, 0, 1080)
    assert screen_target_to_gaze(ScreenTarget(-1920, 540), rect) == (-1.0, 0.0)
    assert screen_target_to_gaze(ScreenTarget(-960, 540), rect) == (0.0, 0.0)
    assert screen_target_to_gaze(ScreenTarget(100, 1200), rect) == (1.0, 1.0)


def test_feedback_is_allowlisted():
    mapper = PetEventMapper()
    assert mapper.feedback("success")["outcome"] == "success"
    assert mapper.feedback("raw_tool_output")["outcome"] == "info"
