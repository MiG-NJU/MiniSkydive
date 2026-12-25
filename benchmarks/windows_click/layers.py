"""Model-only grounding and the actual text-driven MiniSkydive runtime."""

import asyncio
import copy
import tempfile
import time

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.types import ActionResult, ScreenFrame

from .core import mapped, messages, predict
from .desktop import Halt, Invalid, frame


async def grounding(row, cfg, image):
    model = frame(image, cfg.agent)
    row.update(
        input_size=[model.width, model.height],
        hit=False,
        adjusted_hit=False,
        parsed=False,
    )
    client = UnifiedDualModeLLM(cfg.llm)
    try:
        query = messages(model, row["instruction"], cfg.agent.coord_space)
        answer = "".join([chunk async for chunk in client.stream_fast_action(query)])
        row["tokens"] = client.last_usage.get("total_tokens")
    except Exception as exc:
        raise Invalid("model_" + type(exc).__name__) from exc
    finally:
        await client.aclose()
    predict(row, answer, ScreenFrame(b"", *image.size), model, cfg.agent)


class ClickGate:
    """A new gate per case. Never dispatch arbitrary desktop commands."""

    def __init__(self, row, desktop, cfg):
        self.row = row
        self.desktop = desktop
        self.cfg = cfg
        self.done = asyncio.Event()
        self.failure = None
        self.start = time.perf_counter()

    async def execute(self, cmd, model):
        if cmd.verb in ("done", "noop", "say", "escalate", "wait"):
            return ActionResult(cmd)
        if (
            self.done.is_set()
            or cmd.verb != "click"
            or cmd.args.get("button", "left") != "left"
        ):
            return ActionResult(
                cmd, ok=False, error="Only single left clicks are available"
            )
        attempts = self.row["attempts"]
        if len(attempts) >= 3:
            return ActionResult(cmd, ok=False, error="Click budget exhausted")
        try:
            point = mapped(
                cmd,
                ScreenFrame(b"", *self.desktop.size),
                model,
                self.cfg.agent.coord_space,
                self.cfg.agent,
            )
            attempt = await self.desktop.click(point)
            attempt.update(
                prediction=[cmd.args["x"], cmd.args["y"]],
                ms=round(1000 * (time.perf_counter() - self.start)),
            )
            attempts.append(attempt)
            if attempt["passed"] or len(attempts) >= 3:
                self.done.set()
            # A dispatch acknowledgement carries no information about the target.
            return ActionResult(cmd)
        except Exception as exc:  # noqa: BLE001 - hand the exact failure to the runtime owner
            self.failure = exc
            self.done.set()
            return ActionResult(cmd, ok=False, error="Input unavailable")


async def agent(row, config, desktop, image):
    cfg = copy.deepcopy(config)
    cfg.agent.device_target = "windows"
    cfg.agent.allow_slow_bash = False
    cfg.agent.auto_capture_screen = False
    cfg.agent.dry_run = False
    cfg.context.restore_recent_memory = False
    cfg.context.persistent_desktop_memory = False
    gate = ClickGate(row, desktop, cfg)
    latest = frame(image, cfg.agent)
    row.update(input_size=[latest.width, latest.height], mode=cfg.agent.coord_space)

    async def fresh(seq):
        nonlocal latest
        try:
            latest = frame(await desktop.image(), cfg.agent, seq)
            return latest
        except Exception as exc:
            gate.failure = exc
            gate.done.set()
            raise

    with tempfile.TemporaryDirectory(prefix="arena-agent-") as path:
        cfg.context.runs_dir = path
        runtime = SkyDiveRuntime(
            cfg,
            executor=gate,
            asr=MockASR(),
            frame_provider=lambda seq: latest,
            fresh_frame_provider=fresh,
        )
        task = asyncio.create_task(runtime.submit_text(row["instruction"]))
        try:
            while not task.done() and not gate.done.is_set():
                await asyncio.wait([task], timeout=0.05)
                desktop.check()
            if gate.failure:
                raise Halt("agent_input_failed") from gate.failure
            if not gate.done.is_set() and task.result().get("status") == "error":
                raise Invalid("agent_error")
        finally:
            gate.done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await runtime.aclose()
