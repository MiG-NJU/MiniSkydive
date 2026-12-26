"""Extract English text regions from one in-memory JPEG via Windows OCR."""
from pathlib import Path
import base64
import io
import re
import subprocess
import os
if os.environ.get("MINISKYDIVE_PRECISION_OCR") == "1":
    from skydive_agent.desktop_skills import use_packages
    use_packages("ocr")
import numpy as np
from PIL import Image
import json
import sys


def serve(name, description, field, run):
    for raw in sys.stdin.buffer:
        message = json.loads(raw)
        if "id" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        method = message["method"]
        if method == "initialize":
            reply["result"] = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                               "serverInfo": {"name": name, "version": "1.0"}}
        elif method == "tools/list":
            schema = {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}
            reply["result"] = {"tools": [{"name": name, "description": description, "inputSchema": schema}]}
        elif method == "tools/call" and message["params"]["name"] == name:
            try:
                value = run(message["params"]["arguments"][field])
                reply["result"] = {"content": [{"type": "text", "text": value if isinstance(value, str)
                                                else json.dumps(value, ensure_ascii=False)}]}
                if isinstance(value, dict):
                    reply["result"]["structuredContent"] = value
            except Exception:
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": "Tool failed"}]}
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
        print(json.dumps(reply), flush=True)


def refine(gray, x, y, r, b):
    """Recover missed edge words, stopping at gutters on light or dark pages."""
    h = max(1, b - y)
    left, end = max(0, x - h * 10), min(gray.shape[1], r + h * 10)
    strip = gray[y:b, left:end]
    background = np.median(strip)
    contrast = np.abs(strip - background)
    occupied = (contrast > 50).sum(axis=0) >= max(1, round(h * .07))
    # Ignore textured backgrounds. Do not bridge whitespace between columns.
    if occupied.mean() > .85:
        return x, r
    for direction, start in ((-1, x), (1, r-1)):
        gap = 0
        for col in range(start, left-1 if direction < 0 else end, direction):
            if occupied[col-left]:
                x, r = min(x, col), max(r, col+1)
                gap = 0
            else:
                gap += 1
                if gap > .76*h:
                    break
    return x, r


def group(data, gray):
    width, height = data["width"], data["height"]
    lines = []
    for line in data["lines"]:
        row = []
        for word in line["words"]:
            x, y, right, bottom = word["box"]
            if not row or x - row[-1]["box"][2] > 2.2 * max(bottom-y, row[-1]["box"][3]-row[-1]["box"][1]):
                row = []
                lines.append(row)
            row.append(word)

    paragraphs = []
    for row in sorted(lines, key=lambda r: (r[0]["box"][1], r[0]["box"][0])):
        text = ""
        for word in row:
            gap = word["box"][0] - prev if text else 0
            h = word["box"][3] - word["box"][1]
            text += (" " if gap > h * .2 else "") + word["text"]
            prev = word["box"][2]
        if len(re.findall("[A-Za-z]", text)) < 3:
            continue
        xs, ys, rs, bs = zip(*(w["box"] for w in row))
        x, y, r, b = min(xs), min(ys), max(rs), max(bs)
        x, r = refine(gray, x, y, r, b)
        h = max(1, b - y)
        line_box = [x/width, y/height, r/width, b/height]
        for p in reversed(paragraphs):
            l, t, right, bottom = p["box"]
            if (-.15*h <= y-bottom <= 1.05*h and abs(l-x) < 2*h
                    and .62*h <= p["h"] <= 1.6*h and len(p["line_boxes"]) < 128
                    and len(p["text"]) + len(text) < 3600):
                p["line_boxes"].append(line_box)
                p.update(box=[min(l, x), t, max(right, r), b], text=p["text"] + " " + text, h=h)
                break
        else:
            paragraphs.append({"box": [x, y, r, b], "text": text, "h": h, "line_boxes": [line_box]})
    regions = []
    for p in paragraphs[:80]:
        x, y, r, b = p["box"]
        regions.append({"box": [x/width, y/height, r/width, b/height], "text": p["text"],
                        "line_boxes": p["line_boxes"]})
    return {"regions": regions}


def paragraphs(jpeg):
    if os.environ.get("MINISKYDIVE_PRECISION_OCR") == "1":
        from skydive_agent.desktop_skills.vision import decode, recognize
        img = decode(jpeg)
        lines = [{"words": [item]} for item in recognize(img)]
        data = {"width": img.width, "height": img.height, "lines": lines}
        return group(data, np.asarray(img.convert("L")))
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with Image.open(io.BytesIO(base64.b64decode(jpeg))) as src:
        scale = min(1.5, 3000 / max(src.size))
        image = src.resize(tuple(round(n * scale) for n in src.size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=95)
    output = subprocess.run(
        [str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File", str(Path(__file__).with_name("ocr.ps1"))],
        input=base64.b64encode(buf.getvalue()), stdout=subprocess.PIPE, check=True,
        timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return group(json.loads(output.stdout), np.asarray(image.convert("L")))


if __name__ == "__main__":
    serve("paragraphs", "Find English paragraphs using Windows OCR", "jpeg", paragraphs)
