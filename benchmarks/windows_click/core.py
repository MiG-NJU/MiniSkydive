"""Deterministic cases and scoring. All scoring points use viewport physical pixels."""

import hashlib
import inspect
import math
import random
import re
from statistics import mean, median

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.api.skydive_session import translate_command_to_skydive

VERSION = "point-v2"
# Preserve the original layout seeds across visual revisions.
SEEDS = "point-v1"
PROMPT = "grounding-v1"


def cases(n, seed):
    for block in range((n + 9) // 10):
        slots = [(k, l) for k in ("geo", "gui") for l in range(1, 6)]
        random.Random(f"{SEEDS}/{seed}/{block}").shuffle(slots)
        for i, (kind, level) in enumerate(slots, 10 * block):
            if i >= n:
                return
            key = f"{VERSION}/{seed}/{i + 1:04d}"
            yield {
                "id": key,
                "kind": kind,
                "level": level,
                "seed": int(
                    hashlib.sha256(key.replace(VERSION, SEEDS).encode()).hexdigest()[
                        :8
                    ],
                    16,
                ),
            }


def inside(row, point):
    if point is None:
        return False
    x, y, w, h = row["box"]
    a, b = point
    if row["shape"] == "circle":
        return math.hypot(a - x - w / 2, b - y - h / 2) <= w / 2
    return x <= a < x + w and y <= b < y + h


def center(row):
    x, y, w, h = row["box"]
    return [round(x + w / 2), round(y + h / 2)]


def messages(frame, instruction, mode):
    rule = (
        "Normalize each axis independently to 0..1000."
        if mode == "normalized"
        else f"Use screenshot pixels ({frame.width} x {frame.height}), origin top left."
    )
    return [
        {
            "role": "system",
            "content": "Locate the requested element's center. "
            + rule
            + " Output only: click X Y",
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": frame.data_url()}},
                {"type": "text", "text": instruction},
            ],
        },
    ]


def mapped(cmd, full, frame, mode, agent):
    kwargs = {}
    if (
        "normalized_pointer_offset"
        in inspect.signature(translate_command_to_skydive).parameters
    ):
        kwargs["normalized_pointer_offset"] = (
            getattr(agent, "normalized_pointer_offset_x", 0),
            getattr(agent, "normalized_pointer_offset_y", 0),
        )
    _, target = translate_command_to_skydive(
        cmd, full, model_frame=frame, coord_space=mode, **kwargs
    )
    return [target["x"], target["y"]]


def predict(row, output, full, frame, agent):
    mode = agent.coord_space
    row.update(hit=False, adjusted_hit=False, parsed=False)
    if not re.fullmatch(r"click\s+-?[0-9]{1,8}\s+-?[0-9]{1,8}", output.strip()):
        row["reason"] = "format"
        return
    cmd = parse_action_line(output.strip())
    x, y = cmd.args["x"], cmd.args["y"]
    row.update(parsed=True, prediction=[x, y])
    limits = (
        (1000, 1000) if mode == "normalized" else (frame.width - 1, frame.height - 1)
    )
    if not (0 <= x <= limits[0] and 0 <= y <= limits[1]):
        row["reason"] = "out_of_bounds"
        return
    raw = [
        v * (dim - 1) / limit
        for v, dim, limit in zip((x, y), (full.width, full.height), limits)
    ]
    adjusted = mapped(cmd, full, frame, mode, agent)
    row.update(
        point=raw,
        adjusted=adjusted,
        hit=inside(row, raw),
        adjusted_hit=inside(row, adjusted),
    )


def score(row):
    if row["layer"] == "L1":
        row["target_hit"] = row.get("hit", False)
        row["hit"] = bool(
            row.get("events")
            and row.get("point") is not None
            and any(e["type"] == "pointerdown" for e in row["events"])
        )
    if row["layer"] == "L3":
        attempts = row["attempts"]
        row.update(
            hit=bool(attempts and attempts[0].get("hit")),
            success=any(a.get("passed") for a in attempts),
            first_success=bool(attempts and attempts[0].get("passed")),
        )
    if row.get("point") is not None:
        dx, dy = [p - c for p, c in zip(row["point"], center(row))]
        row.update(dx=dx, dy=dy, error=math.hypot(dx, dy))


def summary(rows, planned):
    valid = [r for r in rows if not r.get("invalid")]
    result = {
        "planned": planned,
        "valid": len(valid),
        "invalid": len(rows) - len(valid),
        "unrun": planned - len(rows),
    }
    if not valid:
        return result

    def avg(values):
        return round(mean(values), 5) if values else None

    for key in ("hit", "adjusted_hit", "parsed", "dx", "dy", "error", "ms", "success"):
        result[key] = avg([r[key] for r in valid if key in r])
    errors = sorted(r["error"] for r in valid if "error" in r)
    if errors:
        result.update(
            p95=errors[math.ceil(0.95 * len(errors)) - 1], median=median(errors)
        )
    if valid[0]["layer"] == "L1":
        result.update(
            target_hit=avg([r["target_hit"] for r in valid]),
            max_error=max(errors, default=None),
        )
    if valid[0]["layer"] == "L2":
        result["tokens"] = (
            sum(r.get("tokens") or 0 for r in valid)
            if any(r.get("tokens") is not None for r in valid)
            else None
        )
    if valid[0]["layer"] == "L3":
        result.update(
            recovery=avg([r["success"] for r in valid if not r["first_success"]]),
            attempts=avg([len(r["attempts"]) for r in valid]),
            timeout=avg([r.get("reason") == "timeout" for r in valid]),
            completed_ms=avg([r["ms"] for r in valid if r["success"]]),
        )
    return result
