"""Portable offline reports. No local file references or remote assets."""

import argparse
import base64
import json
from pathlib import Path


def load(folder):
    meta = json.loads((folder / "run.json").read_text(encoding="utf8"))
    path = folder / "cases.jsonl"
    rows = (
        [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        if path.exists()
        else []
    )
    for r in rows:
        if "evidence" in r:
            file = folder / Path(r["evidence"]).name
            if file.is_file() and file.suffix == ".png":
                r["image"] = (
                    "data:image/png;base64,"
                    + base64.b64encode(file.read_bytes()).decode()
                )
    return {"meta": meta, "rows": rows}


def compare_rows(current, previous):
    old = {(r["layer"], r["id"]): r for r in previous["rows"]}
    for r in current["rows"]:
        prior = old.pop((r["layer"], r["id"]), None)
        if not prior:
            r["change"] = "缺少基线"
        elif (
            prior.get("invalid")
            or r.get("invalid")
            or any(
                prior.get(k) != r.get(k)
                for k in ("kind", "level", "instruction", "seed")
            )
        ):
            r["change"] = "不可比"
        else:
            key = {"L1": "error", "L2": "hit", "L3": "success"}[r["layer"]]
            a, b = r.get(key), prior.get(key)
            if a is None or b is None:
                r["change"] = "不可比"
            else:
                delta = (a - b) * (-1 if key == "error" else 1)
                r["change"] = "进步" if delta > 0 else "退步" if delta < 0 else "持平"
            r["baseline"] = {"value": b, "box": prior.get("box")}
    return [f"{layer} {key}" for layer, key in old]


def report(out, compare=None):
    data = load(out)
    for layer in data["meta"]["layers"]:
        modes = {r["mode"] for r in data["rows"] if r["layer"] == layer and "mode" in r}
        data["meta"]["summary"][layer]["mode"] = ", ".join(sorted(modes))
    if compare:
        previous = load(compare)
        data["old"] = previous["meta"]
        data["previousRows"] = previous["rows"]
        data["missing"] = compare_rows(data, previous)
    template = Path(__file__).with_name("report.html").read_text(encoding="utf8")
    payload = json.dumps(data, ensure_ascii=False).replace("<", r"\u003c")
    (out / "report.html").write_text(
        template.replace("__DATA__", payload), encoding="utf8"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    p.add_argument("--compare", type=Path)
    args = p.parse_args()
    report(args.folder, args.compare)
