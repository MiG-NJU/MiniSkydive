"""High-resolution local OCR, region selection and text-aligned annotation."""
import base64
import io
import re
import unicodedata

from . import InputError, use_packages


def rectangle(points, w, h):
    xs, ys = zip(*points)
    return [max(0, int(min(xs))), max(0, int(min(ys))), min(w, int(max(xs))), min(h, int(max(ys)))]


def recognize(image):
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1, max_side_len=3200)
    rows, _ = engine(np.asarray(image.convert("RGB"))[:, :, ::-1].copy(),
                     use_cls=False, return_word_box=True, text_score=.55)
    lines = []
    for corners, text, score, *extra in rows or []:
        if not text.strip():
            continue
        chars = extra[0] if extra else []
        lines.append({"box": rectangle(corners, *image.size), "text": text,
                      "chars": [rectangle(poly, *image.size) for poly in chars]})
    return lines


def select_region():
    import tkinter as tk
    from ..actions.windows_executor import enable_windows_dpi_awareness
    enable_windows_dpi_awareness()
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", .32)
    w, h = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{w}x{h}+0+0")
    canvas = tk.Canvas(root, bg="#07182a", cursor="crosshair", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_text(w//2, 44, fill="white", text="拖动框选区域   ·   Esc 取消",
                       font=("Microsoft YaHei UI", 17, "bold"))
    rect = canvas.create_rectangle(0, 0, 0, 0, outline="#44ffe1", width=4)
    start = []
    result = []

    def begin(e):
        start[:] = [e.x, e.y]
        drag(e)

    def drag(e):
        if start:
            canvas.coords(rect, *start, e.x, e.y)

    def finish(e):
        if start:
            l, t, r, b = rectangle([start, (e.x, e.y)], w, h)
            if r-l > 5 and b-t > 5:
                result.extend([l/w, t/h, r/w, b/h])
                root.destroy()

    canvas.bind("<ButtonPress-1>", begin)
    canvas.bind("<B1-Motion>", drag)
    canvas.bind("<ButtonRelease-1>", finish)
    root.bind("<Escape>", lambda e: root.destroy())
    root.after(60000, root.destroy)
    root.focus_force()
    root.mainloop()
    if not result:
        raise InputError("已取消框选。")
    return result


def parse_box(query):
    # All four edges are percentages of primary screen dimensions.
    match = re.fullmatch(r"(\d{1,3})%?[,， ]+(\d{1,3})%?[,， ]+(\d{1,3})%?[,， ]+(\d{1,3})%?(?:\s+(.*))?", query)
    if not match:
        return None
    l, t, r, b = [int(x) / 100 for x in match.groups()[:4]]
    if not (0 <= l < r <= 1 and 0 <= t < b <= 1):
        raise InputError("请按左、上、右、下输入 0 到 100 之间的百分比。")
    return [l, t, r, b], match[5] or "选中区域"


def decode(jpeg):
    from PIL import Image
    with Image.open(io.BytesIO(base64.b64decode(jpeg))) as src:
        return src.convert("RGB")


def ocr(query, jpeg):
    use_packages("ocr")
    image = decode(jpeg)
    region = parse_box(query)
    if query in ("框选", "选区", "区域"):
        region = select_region(), ""
    elif not region and query not in ("", "全屏"):
        raise InputError("可用「识别屏幕文字」「识别屏幕文字 框选」或给出四个百分比。")
    if region:
        crop = tuple(round(n*size) for n, size in zip(region[0], image.size * 2))
        image = image.crop(crop)
    lines = recognize(image)
    return "\n".join(line["text"] for line in lines) or "没有识别到文字。"


def _adjacent(first, second):
    x, y, r, b = first
    l, t, right, bottom = second
    h = max(1, b-y)
    return (0.6*h <= bottom-t <= 1.6*h and -.2*h <= t-b <= 1.2*h
            and abs(l-x) <= 2*h and max(x, l) < min(r, right))


def keyword_regions(lines, keyword, size):
    needle = "".join(keyword.casefold().split())
    if not needle:
        raise InputError("请输入要框选的文字。")
    groups = []
    for line in lines:
        if not groups or len(groups[-1]) >= 128 or not _adjacent(groups[-1][-1]["box"], line["box"]):
            groups.append([])
        groups[-1].append(line)

    matches = []
    for group in groups:
        chunks, spans = [], []
        start = 0
        for line in group:
            src = "".join(line["text"].casefold().split())
            chars = line["chars"]
            if len(chars) == len(line["text"]):
                chars = [box for c, box in zip(line["text"], chars)
                         if not c.isspace() for _ in c.casefold()]
            chunks.append(src)
            spans.append((start, start + len(src), chars, line["box"]))
            start += len(src)
        for match in re.finditer(re.escape(needle), "".join(chunks)):
            boxes = []
            for start, end, chars, coords in spans:
                lo, hi = max(start, match.start()), min(end, match.end())
                if lo >= hi:
                    continue
                if len(chars) == end - start:
                    coords = _union(chars[lo-start:hi-start])
                if coords[0] < coords[2] and coords[1] < coords[3]:
                    boxes.append([n/d for n, d in zip(coords, size * 2)])
            if boxes:
                note = {"box": _union(boxes)}
                if len(boxes) > 1:
                    note["line_boxes"] = boxes
                matches.append(note)
            if len(matches) == 6:
                return matches
    return matches


def _union(boxes):
    xs, ys, rs, bs = zip(*boxes)
    return [min(xs), min(ys), max(rs), max(bs)]


def annotate(query, jpeg):
    region = parse_box(unicodedata.normalize("NFKC", query))
    if region:
        return {"regions": [{"box": region[0], "text": region[1]}]}
    if not query or query.startswith("手选"):
        return {"regions": [{"box": select_region(), "text": query[2:].strip() or "选中区域"}]}
    use_packages("ocr")
    image = decode(jpeg)
    keyword, _, label = query.partition("|")
    matches = keyword_regions(recognize(image), keyword, image.size)
    if not matches:
        raise InputError("未找到目标文字，可改用「标注区域 手选」拖动框选。")
    return {"regions": [{**match, "text": label.strip() or keyword.strip()} for match in matches]}
