from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from windows.mac_ui_render import MacRenderer, compute_layout


def _base_state() -> dict[str, Any]:
    return {
        "scale": 1.0,
        "theme": "dark",
        "root_x": 0,
        "root_y": 0,
        "backdrop": None,
        "status": {"label": "LISTENING"},
        "live_on": True,
        "draft_has_text": False,
        "draft_text": "",
        "entry_focused": False,
        "task_active": False,
        "drawer": "none",
        "bubble": None,
        "connection_note": None,
        "tasks": [],
        "active_task_title": None,
        "active_notes": [],
        "anim_t": 0.0,
        "mic_level": 0.3,
        "ink_tool": "pen",
        "ink_color": "coral",
        "draw_mode_active": False,
        "route_captions": True,
        "api_values": {},
        "api_asr_mode": "local",
        "api_banner": "",
        "api_saving": False,
    }


def test_mac_bar_layout_and_hit_regions():
    state = _base_state()
    layout = compute_layout(state)
    assert layout.width == 620.0
    assert layout.height == 82.0
    assert layout.action_kind == "none"
    assert layout.entry[0] > layout.pill[0] + layout.pill[2]

    img, hits, rendered_layout = MacRenderer().render(state)
    assert isinstance(img, Image.Image)
    assert img.size == (620, 82)
    assert rendered_layout.height == 82.0
    actions = {h[4] for h in hits}
    assert {"live", "entry", "drawer_ink", "drawer_api", "drawer_activity", "settings"} <= actions


def test_mac_action_button_switches_between_send_and_stop():
    state = _base_state()
    state["drawer"] = "none"
    state["draft_has_text"] = True
    layout = compute_layout(state)
    assert layout.action_kind == "send"
    assert layout.action is not None and layout.action[2] == 30.0

    state["task_active"] = True
    layout = compute_layout(state)
    assert layout.action_kind == "stop"
    assert layout.action is not None and layout.action[2] == 64.0


def test_mac_drawers_expand_panel_upwards():
    state = _base_state()
    base_h = compute_layout(state).height

    state["drawer"] = "ink"
    ink_h = compute_layout(state).height
    _, hits, _ = MacRenderer().render(state)
    assert ink_h == base_h + 136.0 + 10.0
    assert any(h[4] == "ink_color" for h in hits)
    assert any(h[4] == "toggle_draw" for h in hits)

    state["drawer"] = "api"
    state["api_asr_mode"] = "local"
    local_h = compute_layout(state).height
    state["api_asr_mode"] = "http"
    http_h = compute_layout(state).height
    assert http_h > local_h > base_h

    state["drawer"] = "activity"
    state["active_task_title"] = "Do something"
    state["active_notes"] = ["Action", "Thinking"]
    act_h = compute_layout(state).height
    assert act_h > base_h


def test_mac_light_theme_and_bubble_render():
    state = _base_state()
    state["theme"] = "light"
    state["bubble"] = {"text": "中文回复 with mixed text", "is_transcript": False}
    img, hits, layout = MacRenderer().render(state)
    assert img.size == (620, int(round(layout.height)))
    assert any(h[4] == "bubble_close" for h in hits)