"""Run from the repository root with python -m benchmarks.windows_click.runner."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from playwright.async_api import async_playwright

from skydive_agent.actions.windows_executor import enable_windows_dpi_awareness
from skydive_agent.agent import runtime
from skydive_agent.config import load_config

from .core import PROMPT, VERSION, cases, center, score, summary
from .desktop import Desktop, Halt, Invalid
from .layers import agent, grounding
from .report import report


async def evaluate(d, row, cfg, args, out):
    row.update(await d.show(row))
    row["layout"] = hashlib.sha256(
        json.dumps([row[k] for k in ("instruction", "box", "stage", "shape")]).encode()
    ).hexdigest()[:16]
    image = await d.image()
    row["hit"] = False
    if row["layer"] == "L2":
        row.update(adjusted_hit=False, parsed=False)
    row["mode"] = cfg.agent.coord_space if row["layer"] == "L2" else "pixel"
    start = time.perf_counter()
    try:
        async with asyncio.timeout(args.timeout):
            if row["layer"] == "L1":
                row.update(await d.click(center(row)))
            elif row["layer"] == "L2":
                await grounding(row, cfg, image)
            else:
                await agent(row, cfg, d, image)
        await d.verify()
    except TimeoutError:
        row["reason"] = "timeout"
    except Invalid as exc:
        row["invalid"] = str(exc)
        raise
    finally:
        row["ms"] = round(1000 * (time.perf_counter() - start))
        score(row)
        if (
            not row.get("success", row["hit"])
            or not row.get("adjusted_hit", True)
            or not row["hit"]
            or not row.get("target_hit", True)
        ):
            name = f"{row['layer']}-{row['id'].split('/')[-1]}.png"
            image.save(out / name)
            row["evidence"] = name


async def run(args):
    enable_windows_dpi_awareness()
    cfg = load_config(args.config)
    native = cfg.agent.coord_space
    cfg.llm.fallback_base_url = ""
    cfg.llm.fallback_model = ""
    layers = ["L1", "L2", "L3"] if args.layer == "all" else [args.layer]
    n = args.count or (10 if args.preset == "quick" else 100)
    out = args.out / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True)
    meta = {
        "version": VERSION,
        "seed": args.seed,
        "count": n,
        "layers": layers,
        "model": cfg.llm.model,
        "prompt": PROMPT,
        "coord": args.coord or native,
        "timeout": args.timeout,
        "max_edge": cfg.agent.watch_max_edge,
        "jpeg_quality": cfg.agent.jpeg_quality,
    }
    source = Path(runtime.__file__).resolve().parents[1]
    meta["agent_hash"] = hashlib.sha256(
        b"".join(p.read_bytes() for p in sorted(source.rglob("*.py")))
    ).hexdigest()[:16]
    try:
        meta["commit"] = (
            await asyncio.to_thread(
                subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True
            )
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        meta["commit"] = "unknown"
    print(out, meta, flush=True)
    rows = []
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel=args.browser,
                headless=False,
                args=[
                    "--window-size=1100,760" if args.windowed else "--start-maximized",
                    "--disable-infobars",
                ],
            )
            try:
                page = await browser.new_page(no_viewport=True, offline=True)
                d = Desktop(page)
                meta["environment"] = await d.start()
                print(meta["environment"], flush=True)
                manifest = list(cases(n, args.seed))
                (out / "manifest.json").write_text(
                    json.dumps(manifest, indent=2), encoding="utf8"
                )
                with (out / "cases.jsonl").open("w", encoding="utf8") as f:
                    for layer in layers:
                        cfg.agent.coord_space = args.coord or native
                        errors = 0
                        for item in manifest:
                            row = dict(item, layer=layer, attempts=[])
                            try:
                                await evaluate(d, row, cfg, args, out)
                                errors = 0
                            except Invalid as exc:
                                row["invalid"] = str(exc)
                                errors += 1
                                if isinstance(exc, Halt) or errors >= 2:
                                    raise Halt(str(exc)) from exc
                            except BaseException as exc:
                                row["invalid"] = type(exc).__name__
                                raise
                            finally:
                                rows.append(row)
                                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                                f.flush()
                                print(
                                    layer,
                                    item["id"],
                                    row.get(
                                        "invalid",
                                        row.get(
                                            "reason", row.get("success", row.get("hit"))
                                        ),
                                    ),
                                    flush=True,
                                )
            finally:
                await browser.close()
    except Halt as exc:
        meta["stop"] = str(exc)
    finally:
        meta["summary"] = {
            k: summary([r for r in rows if r["layer"] == k], n) for k in layers
        }
        (out / "run.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8"
        )
        print(meta["summary"], flush=True)
        report(out, args.compare)
    return int(any(r.get("invalid") for r in rows) or len(rows) != n * len(layers))


def main():
    parser = argparse.ArgumentParser(
        description="Arena click benchmark (exclusive foreground, Esc stops)"
    )
    parser.add_argument("--layer", choices=["all", "L1", "L2", "L3"], default="all")
    sizes = parser.add_mutually_exclusive_group()
    sizes.add_argument("--preset", choices=["quick", "standard"], default="quick")
    sizes.add_argument("--count", type=int)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument(
        "--coord",
        choices=["normalized", "pixel"],
        help="L2 and L3, defaults to agent.coord_space",
    )
    parser.add_argument("--out", type=Path, default=Path("runs/windows-click"))
    parser.add_argument("--compare", type=Path)
    parser.add_argument(
        "--windowed",
        action="store_true",
        help="Use a smaller browser window for comparison",
    )
    parser.add_argument(
        "--browser", choices=["chrome", "msedge", "chromium"], default="chrome"
    )
    args = parser.parse_args()
    if (args.count is not None and args.count < 1) or args.timeout < 1:
        parser.error("count and timeout must be positive")
    if os.name != "nt":
        parser.error("Live evaluation requires Windows")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
