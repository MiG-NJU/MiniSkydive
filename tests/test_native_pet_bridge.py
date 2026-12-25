"""Test animation metadata and the private subprocess protocol without a GPU."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

from windows.native_pet import NativePet
from windows.pet_motion import PetMotion, action_event


def wait_for(test, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = test()
        if result:
            return result
        time.sleep(.01)
    raise AssertionError("timed out waiting for pet")


def test_only_agent_command_metadata():
    secret = "secret text never sent to renderer"
    typed = action_event(SimpleNamespace(verb="type", args={"text": secret}), 1, lambda x, y: (x, y))
    assert typed == {"id": 1, "verb": "type", "count": 24}
    assert secret not in json.dumps(typed)
    drag = action_event(SimpleNamespace(verb="drag", args={"x1": 10, "y1": 20, "x2": 40, "y2": 50}),
                        2, lambda x, y: (x*2, y*2))
    assert drag["point"] == (20, 40) and drag["end"] == (80, 100)
    assert action_event(SimpleNamespace(verb="open_app", args={"text":"notepad"}), 3, None) is None


def test_click_double_click_and_cancel():
    now = [0.]
    motion = PetMotion(clock=lambda: now[0])
    def pose(t):
        now[0] = t
        return motion.pose((500, 500), (1000, 1000))
    assert not pose(0)["on_mouse"]
    motion.start({"id": 1, "verb":"double_click", "point": (100, 100)})
    motion.end(1)
    assert pose(.01)["mouse_click"]
    assert not pose(.16)["mouse_click"]
    assert pose(.25)["mouse_click"]
    assert motion.look[0] < 0 and motion.look[1] < 0
    motion.phase("stopped")
    assert not pose(.29)["mouse_click"] and not motion.queue


def test_drag_and_keyboard_pulses():
    now = [0.]
    motion = PetMotion(clock=lambda: now[0])
    motion.start({"id":1, "verb":"drag", "point":(100,100), "end":(800,800)})
    motion.end(1)
    motion.pose((500,500),(1000,1000))
    now[0] = .16
    pose = motion.pose((500,500),(1000,1000))
    assert pose["mouse_click"] and 100 < motion.target[0] < 800
    now[0] = .35
    motion.pose((500,500),(1000,1000))
    motion.start({"id":2,"verb":"hotkey"})
    motion.end(2)
    pose = motion.pose((500,500),(1000,1000))
    assert pose["down"] == {ord("F"),ord("J")}


def test_private_pipe_transport(monkeypatch):
    real_popen = subprocess.Popen
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    code = """
import json,sys,os
assert "OPENAI_API_KEY" not in os.environ
print(json.dumps({"kind":"ready","version":1,"skin":"black","rect":[10,20,310,320]}),flush=True)
for line in sys.stdin:
    msg=json.loads(line)
    if msg["kind"]=="passthrough":
        print(json.dumps({"kind":"ack","id":msg["id"]}),flush=True)
    elif msg["kind"]=="pose":
        print(json.dumps({"kind":"echo","pose":msg}),flush=True)
"""
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: real_popen(
        [sys.executable,"-u","-c",code], **kw))
    bridge = NativePet("unused")
    try:
        def ready():
            bridge.poll()
            return bridge.ready
        wait_for(ready)
        assert bridge.rect == (10,20,310,320)
        bridge.pose("working", (300,400), {"down":{ord("F")}, "text":"must-not-leak",
                                            "mouse_action":"must-not-leak"})
        def receive():
            return next((e for e in bridge.poll() if e["kind"]=="echo"), None)
        result = wait_for(receive)
        assert "must-not-leak" not in json.dumps(result)
        assert result["pose"]["left_key"] and result["pose"]["point"] == [300,400]
        assert result["pose"]["gaze"] == [(290 / 300) * 2 - 1, 1]
        assert result["pose"]["version"] == 1
        assert bridge.passthrough(True)
        assert not bridge.closed
        bridge.passthrough(False)
    finally:
        bridge.close()
        bridge.process.wait(timeout=3)


def test_terminal_states_flush_pending_input_and_ignore_late_events():
    for state in ("done", "error", "stopped"):
        now = [0.]
        motion = PetMotion(clock=lambda: now[0])
        def frame():
            return motion.pose((500, 500), (1000, 1000))
        motion.begin()
        motion.start({"id": 1, "verb": "mouse_down", "point": (450, 600)})
        assert frame()["mouse_click"]
        motion.start({"id": 2, "verb": "type"})
        motion.phase(state)
        assert not frame()["mouse_click"] and not motion.queue
        now[0] = 2.
        frame()
        motion.start({"id": 3, "verb": "type"})
        assert not frame()["down"]
        motion.begin()
        motion.start({"id": 4, "verb": "press"})
        assert frame()["down"] == {ord("F")}
        now[0] += .16
        assert not frame()["down"]


def test_move_burst_keeps_latest_target():
    motion = PetMotion()
    for i in range(40):
        motion.start({"id": i, "verb": "move", "point": (i, 100)})
        motion.end(i)
    motion.pose((100, 100), (200, 200))
    assert motion.target == (39, 100) and not motion.queue


def test_bad_handshake_or_missing_ack_fails_closed(monkeypatch):
    real_popen = subprocess.Popen
    for skin in ("other", "black"):
        code = """
import sys, json, time
print(json.dumps({"kind":"ready","version":1,"skin":sys.argv[1],"rect":[0,0,400,320]}),flush=True)
time.sleep(10)
"""
        monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: real_popen(
            [sys.executable, "-u", "-c", code, skin], **kw))
        bridge = NativePet("unused")
        try:
            wait_for(lambda: (bridge.poll(), bridge.ready or bridge.closed)[1])
            if skin == "black":
                assert bridge.passthrough(True) is False
            assert bridge.closed and not bridge.ready
        finally:
            bridge.close()
            bridge.process.wait(timeout=3)
