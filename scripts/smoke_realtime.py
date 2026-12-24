"""Opt-in paid realtime smoke test. No screen capture, mic, or real input events.

Run after installing the project with python scripts/smoke_realtime.py --model MODEL.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import io
import os

from PIL import Image

from skydive_agent.config import LLMConfig
from skydive_agent.llm.gemini_live import DEFAULT_LIVE_MODEL, DEFAULT_LIVE_URL
from skydive_agent.llm.realtime_bridge import DEFAULT_OPENAI_MODEL, DEFAULT_OPENAI_URL, RealtimeSessionBridge
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def screen(color: str, seq: int) -> ScreenFrame:
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), color).save(buf, "JPEG")
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=400, height=300, seq=seq)


async def run(key: str, model: str) -> None:
    google = model.startswith("gemini-")
    config = LLMConfig(dialect="gemini_live" if google else "openai_realtime",
                       base_url=DEFAULT_LIVE_URL if google else DEFAULT_OPENAI_URL,
                       model=model, api_key_value=key)
    moves = []
    captions = []
    results = []
    finished = asyncio.Event()
    frame = screen("red", 0)

    async def capture(seq: int) -> ScreenFrame:
        nonlocal frame
        frame = screen("blue" if len(moves) == 1 else "green", seq)
        return frame

    async def simulate(cmd: ActionCommand, _) -> ActionResult:
        if cmd.verb == "move":
            moves.append((cmd.args["x"], cmd.args["y"]))
        elif cmd.verb == "say":
            captions.append(cmd.args["text"])
        return ActionResult(command=cmd, ok=cmd.verb in ("move", "say"), simulated=True)

    async def ignore(*args, **kwargs):
        pass

    async def close(outcome, reason):
        results.append(outcome)
        finished.set()

    bridge = RealtimeSessionBridge(
        cfg_getter=lambda: config, coord_space_getter=lambda: "normalized",
        max_steps_getter=lambda: 2, latest_frame_getter=lambda: frame,
        fresh_frame_capturer=capture, action_executor=simulate,
        event_emitter=ignore, label_setter=ignore, on_task_open=ignore,
        on_task_close=close, pcm24_to_16k=lambda data: data,
    )
    try:
        sent = await bridge.submit_text(
            "This is a simulated desktop. Use desktop_action to move the pointer to (500, 500). "
            "If the image returned with the result is blue, move to (200, 700) and report "
            "the new dominant color from the second result in English. Otherwise report the first result color."
        )
        if not sent:
            raise RuntimeError("Live setup or send failed")
        await asyncio.wait_for(finished.wait(), timeout=35)
        if moves != [(500, 500), (200, 700)] or results != ["completed"] or "green" not in " ".join(captions).lower():
            raise RuntimeError(f"Unexpected model result ({len(moves)} simulated moves, {len(captions)} captions)")
        print(f"PASS {model}: simulated moves {moves}, verified final screen color (green).")
    finally:
        await bridge.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, choices=(
        DEFAULT_LIVE_MODEL, "gemini-4-live", DEFAULT_OPENAI_MODEL, "gpt-realtime-2.1",
    ))
    args = parser.parse_args()
    env = "GEMINI_API_KEY" if args.model.startswith("gemini-") else "OPENAI_API_KEY"
    token = os.environ.get(env) or getpass.getpass()
    if not token:
        raise SystemExit(f"{env} is required")
    asyncio.run(run(token, args.model))
