"""macOS-style floating companion renderer for the Windows client.

The macOS app uses SwiftUI (.regularMaterial capsules, SF Symbols, adaptive
light/dark colors).  This module paints an equivalent look with Pillow and
returns hit regions so the native Tk host can keep all protocol behaviour.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

UI_WIN_W = 620.0
UI_CARD_X = 30.0
UI_CARD_W = 560.0
UI_TOP = 14.0
UI_BOTTOM = 16.0
UI_GAP = 10.0
UI_BAR_H = 52.0
UI_BAR_R = 26.0
UI_CARD_R = 16.0

INK_SWATCHES: list[tuple[str, tuple[int, int, int]]] = [
    ("coral", (255, 104, 92)),
    ("amber", (255, 212, 81)),
    ("sky", (69, 184, 255)),
    ("mint", (67, 220, 164)),
    ("violet", (172, 139, 255)),
    ("white", (255, 255, 255)),
    ("ink", (22, 34, 53)),
]

FONT_CACHE: dict[tuple[int, bool, str], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font_path(size: int, bold: bool, family: str) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (size, bold, family)
    cached = FONT_CACHE.get(key)
    if cached is not None:
        return cached
    if family == "mono":
        candidates = (
            r"C:\Windows\Fonts\consolab.ttf" if bold else r"C:\Windows\Fonts\consola.ttf",
            r"C:\Windows\Fonts\courbd.ttf" if bold else r"C:\Windows\Fonts\cour.ttf",
        )
    elif family == "cjk":
        candidates = (
            r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
        )
    else:
        candidates = (
            r"C:\Windows\Fonts\seguisb.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
        )
    for path in candidates:
        try:
            f = ImageFont.truetype(path, max(1, int(size)))
            FONT_CACHE[key] = f
            return f
        except Exception:
            continue
    try:
        f = ImageFont.load_default()
    except Exception:
        f = None  # type: ignore[assignment]
    assert f is not None
    FONT_CACHE[key] = f
    return f


def _has_cjk(text: str) -> bool:
    for ch in text:
        if "\u2e80" <= ch <= "\u9fff" or "\uff00" <= ch <= "\uffef" or "\U0001f300" <= ch <= "\U0001faff":
            return True
    return False


def _palette(theme: str) -> dict[str, Any]:
    if theme == "light":
        return {
            "primary": (28, 28, 34),
            "secondary": (84, 84, 98),
            "tertiary": (118, 118, 132),
            "tint": (248, 248, 253, 168),
            "card_tint": (250, 250, 255, 176),
            "border": (40, 40, 60, 48),
            "divider": (28, 28, 40, 38),
            "field_bg": (238, 238, 246, 235),
            "field_border": (60, 60, 90, 60),
            "pill_off": (28, 28, 40, 24),
            "pill_off_border": (28, 28, 40, 70),
            "switch_off": (28, 28, 40, 42),
            "hover": (28, 28, 46, 22),
            "shadow": (15, 15, 30, 58),
            "button_secondary": (28, 28, 46, 22),
            "button_secondary_border": (28, 28, 46, 42),
            "thumb": (255, 255, 255),
        }
    return {
        "primary": (250, 250, 255),
        "secondary": (202, 202, 218),
        "tertiary": (156, 157, 178),
        "tint": (20, 20, 31, 165),
        "card_tint": (23, 23, 35, 176),
        "border": (255, 255, 255, 38),
        "divider": (255, 255, 255, 34),
        "field_bg": (45, 46, 61, 228),
        "field_border": (255, 255, 255, 34),
        "pill_off": (255, 255, 255, 24),
        "pill_off_border": (255, 255, 255, 78),
        "switch_off": (255, 255, 255, 42),
        "hover": (255, 255, 255, 24),
        "shadow": (0, 0, 8, 105),
        "button_secondary": (255, 255, 255, 24),
        "button_secondary_border": (255, 255, 255, 48),
        "thumb": (255, 255, 255),
    }


ACCENTS: dict[str, tuple[int, int, int]] = {
    "indigo": (99, 102, 241),
    "indigo_hi": (129, 140, 248),
    "sky": (34, 211, 238),
    "emerald": (16, 185, 129),
    "amber": (245, 158, 11),
    "rose": (251, 113, 133),
    "purple": (168, 85, 247),
}


def _status_color(label: str) -> tuple[int, int, int]:
    low = label.lower()
    if any(k in low for k in ("plan", "think")):
        return ACCENTS["indigo_hi"]
    if any(k in low for k in ("search", "recall", "action", "working", "tool", "bash", "hearing")):
        return ACCENTS["sky"]
    if "offline" in low or "retry" in low or "error" in low:
        return ACCENTS["rose"]
    if "paused" in low or "idle" in low:
        return ACCENTS["amber"]
    if "live" in low or "listening" in low:
        return ACCENTS["emerald"]
    return ACCENTS["emerald"]


def _wrap_text(text: str, font: Any, max_width_px: float) -> list[str]:
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        rest = para.rstrip()
        if not rest:
            lines.append("")
            continue
        cur = ""
        for ch in rest:
            test = cur + ch
            try:
                width = font.getlength(test)
            except Exception:
                width = len(test) * 8
            if cur and width > max_width_px:
                lines.append(cur)
                cur = ch
            else:
                cur = test
        lines.append(cur)
    return lines


def _bubble_text_lines(text: str, scale: float, max_width: float) -> tuple[list[str], int]:
    px_size = max(8, int(round(13.5 * scale)))
    font = _font_path(px_size, False, "cjk" if _has_cjk(text) else "ui")
    lines = _wrap_text(text.strip(), font, max_width * scale)
    if len(lines) > 8:
        lines = lines[:8]
        if lines:
            lines[-1] = lines[-1].rstrip("… ") + "…"
    line_h = max(1, int(round(19 * scale)))
    return lines, len(lines) * line_h


@dataclass
class MacLayout:
    width: float
    height: float
    cards: list[tuple[str, float, float, float, float]]
    bar: tuple[float, float, float, float]
    entry: tuple[float, float, float, float]
    pill: tuple[float, float, float, float]
    action: tuple[float, float, float, float] | None
    action_kind: str
    icon_centers: list[tuple[str, float, float]]
    api_entries: dict[str, tuple[float, float, float, float]]


def compute_layout(state: dict[str, Any]) -> MacLayout:
    scale = float(state.get("scale", 1.0))
    cards_meta: list[tuple[str, float]] = []
    if state.get("connection_note"):
        cards_meta.append(("connection", 48.0))
    bubble = state.get("bubble")
    if isinstance(bubble, dict) and str(bubble.get("text", "")).strip():
        _, text_h_phys = _bubble_text_lines(str(bubble.get("text", "")), scale, 532.0)
        text_h = text_h_phys / max(scale, 0.01)
        cards_meta.append(("bubble", min(246.0, max(62.0, 46.0 + text_h))))
    drawer = str(state.get("drawer", "none"))
    if drawer == "ink":
        cards_meta.append(("ink", 136.0))
    elif drawer == "api":
        asr_mode = str(state.get("api_asr_mode", "local"))
        cards_meta.append(("api", 306.0 if asr_mode == "http" else 246.0))
    elif drawer == "activity":
        tasks = state.get("tasks") or []
        active_notes = state.get("active_notes") or []
        if state.get("active_task_title"):
            cards_meta.append(("activity", 104.0 + 19.0 * min(4, len(active_notes))))
        elif tasks:
            cards_meta.append(("activity", 80.0 + 24.0 * min(4, len(tasks))))
        else:
            cards_meta.append(("activity", 132.0))

    cards: list[tuple[str, float, float, float, float]] = []
    y = UI_TOP
    for kind, h in cards_meta:
        cards.append((kind, UI_CARD_X, y, UI_CARD_W, h))
        y += h + UI_GAP
    bar_y = y
    height = bar_y + UI_BAR_H + UI_BOTTOM

    bar = (UI_CARD_X, bar_y, UI_CARD_W, UI_BAR_H)
    pill = (bar[0] + 9.0, bar_y + 8.0, 114.0, 36.0)
    inner_right = bar[0] + bar[2] - 9.0
    icon_names = ["ink", "api", "activity", "settings"]
    icon_centers = [(name, inner_right - 14.0 - 32.0 * (3 - i), bar_y + 26.0) for i, name in enumerate(icon_names)]
    icons_left = inner_right - 124.0
    divider_x = icons_left - 10.0

    task_active = bool(state.get("task_active"))
    has_text = bool(state.get("draft_has_text"))
    action: tuple[float, float, float, float] | None = None
    action_kind = "none"
    action_left = divider_x - 10.0
    if task_active:
        action = (divider_x - 10.0 - 64.0, bar_y + 11.0, 64.0, 30.0)
        action_kind = "stop"
        action_left = action[0]
    elif has_text:
        action = (divider_x - 10.0 - 30.0, bar_y + 11.0, 30.0, 30.0)
        action_kind = "send"
        action_left = action[0]
    entry_x = pill[0] + pill[2] + 10.0
    entry_w = max(60.0, action_left - 10.0 - entry_x)
    entry = (entry_x, bar_y + 11.0, entry_w, 30.0)

    api_entries: dict[str, tuple[float, float, float, float]] = {}
    for kind, cx, cy, cw, ch in cards:
        if kind == "api":
            api_entries = _api_field_rects(cx, cy, cw, ch, str(state.get("api_asr_mode", "local")))
    return MacLayout(
        width=UI_WIN_W,
        height=height,
        cards=cards,
        bar=bar,
        entry=entry,
        pill=pill,
        action=action,
        action_kind=action_kind,
        icon_centers=icon_centers,
        api_entries=api_entries,
    )


def _api_field_rects(x: float, y: float, w: float, h: float, asr_mode: str) -> dict[str, tuple[float, float, float, float]]:
    field_x = x + 86.0
    field_w = w - 14.0 - 86.0 - 14.0
    rects: dict[str, tuple[float, float, float, float]] = {}
    rows = 32.0
    for key in ("llm_url", "llm_model", "llm_key"):
        rects[key] = (field_x, y + rows, field_w, 22.0)
        rows += 26.0
    if asr_mode == "http":
        rows = 176.0
        for key in ("asr_url", "asr_model", "asr_key"):
            rects[key] = (field_x, y + rows, field_w, 22.0)
            rows += 26.0
    return rects


class MacRenderer:
    def __init__(self) -> None:
        self.ss = 3

    def render(self, state: dict[str, Any]) -> tuple[Image.Image, list[tuple[float, float, float, float, str, Any]], MacLayout]:
        scale = float(state.get("scale", 1.0))
        # At >=125% Windows scaling the physical raster is already dense;
        # 2x supersampling is visually equivalent and much cheaper per frame.
        self.ss = 2 if scale >= 1.2 else 3
        theme = str(state.get("theme", "dark"))
        pal = _palette(theme)
        layout = compute_layout(state)
        k = scale * self.ss
        Wp = max(1, int(round(layout.width * scale)))
        Hp = max(1, int(round(layout.height * scale)))
        W = Wp * self.ss
        H = Hp * self.ss
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        hits: list[tuple[float, float, float, float, str, Any]] = []

        def P(v: float) -> int:
            return int(round(v * k))

        def rect(x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
            return (P(x), P(y), P(x + w), P(y + h))

        # Cards first (top → bottom), bar last.
        for kind, cx, cy, cw, ch in layout.cards:
            if kind == "connection":
                self._draw_connection(img, draw, state, pal, cx, cy, cw, ch, P, hits)
            elif kind == "bubble":
                self._draw_bubble(img, draw, state, pal, cx, cy, cw, ch, P, k, hits)
            elif kind == "ink":
                self._draw_ink_drawer(img, draw, state, pal, cx, cy, cw, ch, P, k, hits)
            elif kind == "api":
                self._draw_api_drawer(img, draw, state, pal, cx, cy, cw, ch, P, k, layout, hits)
            elif kind == "activity":
                self._draw_activity_drawer(img, draw, state, pal, cx, cy, cw, ch, P, k, hits)

        bx, by, bw, bh = layout.bar
        self._draw_glass_card(img, state, pal, bx, by, bw, bh, UI_BAR_R, gradient_border=True)
        draw = ImageDraw.Draw(img)
        self._draw_bar_contents(img, draw, state, pal, layout, P, k, hits)

        # Pillow's ImageDraw replaces RGBA pixels instead of compositing.  Any
        # translucent control fill drawn over a card would therefore punch an
        # alpha hole through the glass (and show the raw desktop in Tk's
        # colour-key window).  Lay a tinted backdrop under the union of card
        # shapes so those fills blend over glass and stay fully opaque.
        shape_mask = Image.new("L", (W, H), 0)
        smd = ImageDraw.Draw(shape_mask)
        for _kind, cx, cy, cw, ch in layout.cards:
            smd.rounded_rectangle(rect(cx, cy, cw, ch), max(1, int(round(UI_CARD_R * k))), fill=255)
        bx, by, bw, bh = layout.bar
        smd.rounded_rectangle(rect(bx, by, bw, bh), max(1, int(round(UI_BAR_R * k))), fill=255)
        under = self._backdrop_for(state, 0, 0, layout.width, layout.height)
        if under is not None:
            under = under.resize((W, H), Image.Resampling.BILINEAR).convert("RGBA")
            tint = pal["tint"]
            tint_img = Image.new("RGBA", (W, H), (tint[0], tint[1], tint[2], 255))
            under = Image.blend(under, tint_img, max(0.0, min(1.0, tint[3] / 255.0)))
        else:
            under = Image.new("RGBA", (W, H), (24, 25, 36, 255) if theme != "light" else (238, 238, 246, 255))
        under.putalpha(shape_mask)
        img = Image.alpha_composite(under, img)

        out = img.resize((Wp, Hp), Image.Resampling.LANCZOS)
        return out, hits, layout

    # ------------------------------------------------------------------ glass
    def _backdrop_for(self, state: dict[str, Any], x: float, y: float, w: float, h: float) -> Image.Image | None:
        backdrop = state.get("backdrop")
        if backdrop is None:
            return None
        scale = float(state.get("scale", 1.0))
        rx = float(state.get("root_x", 0))
        ry = float(state.get("root_y", 0))
        x0 = int(round(rx + x * scale))
        y0 = int(round(ry + y * scale))
        x1 = max(x0 + 1, int(round(rx + (x + w) * scale)))
        y1 = max(y0 + 1, int(round(ry + (y + h) * scale)))
        try:
            bw, bh = backdrop.size
            crop = Image.new("RGB", (max(1, x1 - x0), max(1, y1 - y0)), (24, 25, 36))
            sx0, sy0 = max(0, x0), max(0, y0)
            sx1, sy1 = min(bw, x1), min(bh, y1)
            if sx1 > sx0 and sy1 > sy0:
                crop.paste(backdrop.crop((sx0, sy0, sx1, sy1)), (sx0 - x0, sy0 - y0))
            return crop
        except Exception:
            return None

    def _draw_glass_card(
        self,
        img: Image.Image,
        state: dict[str, Any],
        pal: dict[str, Any],
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float,
        *,
        stroke: tuple[int, int, int] | tuple[int, int, int, int] | None = None,
        stroke_alpha: int = 190,
        gradient_border: bool = False,
        tint_override: tuple[int, int, int, int] | None = None,
    ) -> None:
        scale = float(state.get("scale", 1.0))
        ss = self.ss
        k = scale * ss
        W, H = img.size
        x0, y0, x1, y1 = (int(round(x * k)), int(round(y * k)), int(round((x + w) * k)), int(round((y + h) * k)))
        cw, ch = max(1, x1 - x0), max(1, y1 - y0)
        rr = max(1, int(round(radius * k)))
        # Tk's -transparentcolor key needs binary alpha at the window edge; the
        # host quantizes the final frame.  Keep a soft inner sheen instead of an
        # alpha shadow so no dark halo leaks into the transparent region.
        card = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        bg_crop = self._backdrop_for(state, x, y, w, h)
        if bg_crop is not None:
            card = bg_crop.resize((cw, ch), Image.Resampling.BILINEAR).convert("RGBA")
        else:
            card = Image.new("RGBA", (cw, ch), (30, 31, 46, 255))
        tint = tint_override or (pal["card_tint"] if not gradient_border else pal["tint"])
        tint_img = Image.new("RGBA", (cw, ch), (tint[0], tint[1], tint[2], 255))
        # blend backdrop with tint color by tint alpha
        ta = max(0.0, min(1.0, tint[3] / 255.0))
        card = Image.blend(card, tint_img, ta)
        # subtle top sheen / bottom shade
        sheen = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(sheen)
        if state.get("theme", "dark") == "light":
            sdraw.rectangle((0, 0, cw, int(ch * 0.46)), fill=(255, 255, 255, 78))
            sdraw.rectangle((0, int(ch * 0.46), cw, ch), fill=(150, 150, 180, 16))
        else:
            sdraw.rectangle((0, 0, cw, int(ch * 0.48)), fill=(255, 255, 255, 24))
            sdraw.rectangle((0, int(ch * 0.48), cw, ch), fill=(0, 0, 0, 22))
        card = Image.alpha_composite(card, sheen)
        mask = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, cw - 1, ch - 1), rr, fill=255)
        card.putalpha(mask)
        card_draw = ImageDraw.Draw(card)
        if gradient_border:
            self._gradient_outline(card, card_draw, cw, ch, rr, max(1, int(round(1.5 * k))))
        elif stroke is not None:
            col = (stroke[0], stroke[1], stroke[2], stroke_alpha if len(stroke) == 3 else stroke[3])
            card_draw.rounded_rectangle((0, 0, cw - 1, ch - 1), rr, outline=col, width=max(1, int(round(1.3 * k))))
        else:
            bcol = pal["border"]
            card_draw.rounded_rectangle((0, 0, cw - 1, ch - 1), rr, outline=bcol, width=max(1, int(round(1.0 * k))))
        img.alpha_composite(card, dest=(x0, y0))

    def _gradient_outline(self, card: Image.Image, draw: ImageDraw.ImageDraw, cw: int, ch: int, rr: int, width: int) -> None:
        # Indigo → cyan diagonal gradient, masked to the rounded outline.
        a = (99, 102, 241)
        b = (69, 184, 255)
        grad = Image.new("RGBA", (cw, ch))
        gp = grad.load()
        denom = max(1, cw + ch)
        # low-res gradient for speed, then resize
        gw, gh = max(2, cw // max(1, 2)), max(2, ch // max(1, 2))
        small = Image.new("RGB", (gw * 2, gh * 2))
        sp = small.load()
        for yy in range(gh * 2):
            for xx in range(gw * 2):
                t = (xx + yy) / max(1, gw * 2 + gh * 2 - 2)
                sp[xx, yy] = (
                    int(a[0] + (b[0] - a[0]) * t),
                    int(a[1] + (b[1] - a[1]) * t),
                    int(a[2] + (b[2] - a[2]) * t),
                )
        grad = small.resize((cw, ch), Image.Resampling.BILINEAR).convert("RGBA")
        outer = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(outer).rounded_rectangle((0, 0, cw - 1, ch - 1), rr, fill=255)
        inner = Image.new("L", (cw, ch), 0)
        inset = max(1, width)
        ImageDraw.Draw(inner).rounded_rectangle((inset, inset, cw - 1 - inset, ch - 1 - inset), max(1, rr - inset), fill=255)
        from PIL import ImageChops

        ring = ImageChops.subtract(outer, inner)
        grad.putalpha(ring.point(lambda v: int(v * 0.90)))
        card.alpha_composite(grad)

    # ------------------------------------------------------------------ text helpers
    def _font(self, size: float, k: float, *, bold: bool = False, mono: bool = False, cjk: bool = False) -> Any:
        px = max(1, int(round(size * k)))
        fam = "mono" if mono else ("cjk" if cjk else "ui")
        return _font_path(px, bold, fam)

    def _text(self, draw: ImageDraw.ImageDraw, x: float, y: float, text: str, font: Any, fill: tuple[int, ...], anchor: str = "la") -> None:
        draw.text((x, y), text, font=font, fill=fill, anchor=anchor)

    # ------------------------------------------------------------------ cards
    def _draw_connection(self, img, draw, state, pal, x, y, w, h, P, hits) -> None:
        k = float(state.get("scale", 1.0)) * self.ss
        self._draw_glass_card(img, state, pal, x, y, w, h, UI_CARD_R, stroke=ACCENTS["amber"], stroke_alpha=165)
        draw = ImageDraw.Draw(img)
        f = self._font(12.2, k, bold=True)
        f_s = self._font(11.5, k)
        draw.ellipse((P(x + 14), P(y + h / 2 - 5), P(x + 24), P(y + h / 2 + 5)), outline=ACCENTS["amber"], width=max(1, P(1.4)))
        draw.line((P(x + 16), P(y + h / 2 - 3), P(x + 22), P(y + h / 2 + 3)), fill=ACCENTS["amber"], width=max(1, P(1.4)))
        note = str(state.get("connection_note") or "Backend disconnected")
        max_chars = 58
        if len(note) > max_chars:
            note = note[: max_chars - 1] + "…"
        self._text(draw, P(x + 34), P(y + h / 2 - 1), note, f_s, pal["primary"], anchor="lm")
        btn = (x + w - 14 - 92, y + 9, 92, 30)
        draw.rounded_rectangle((P(btn[0]), P(btn[1]), P(btn[0] + btn[2]), P(btn[1] + btn[3])), P(8), fill=pal["button_secondary"], outline=pal["button_secondary_border"], width=max(1, P(1)))
        self._text(draw, P(btn[0] + btn[2] / 2), P(btn[1] + btn[3] / 2), "Reconnect", self._font(11.8, k, bold=True), pal["primary"], anchor="mm")
        hits.append((btn[0], btn[1], btn[0] + btn[2], btn[1] + btn[3], "reconnect", None))

    def _draw_bubble(self, img, draw, state, pal, x, y, w, h, P, k, hits) -> None:
        bubble = state.get("bubble") or {}
        text = str(bubble.get("text", "")).strip()
        is_transcript = bool(bubble.get("is_transcript"))
        accent = ACCENTS["sky"] if is_transcript else ACCENTS["indigo_hi"]
        self._draw_glass_card(img, state, pal, x, y, w, h, UI_CARD_R, stroke=accent, stroke_alpha=185)
        draw = ImageDraw.Draw(img)
        # header dot + label
        draw.ellipse((P(x + 14), P(y + 16), P(x + 20), P(y + 22)), fill=accent)
        label = "LIVE VOICE" if is_transcript else "MINISKYDIVE"
        self._text(draw, P(x + 26), P(y + 19), label, self._font(9.5, k, bold=True, mono=True), accent, anchor="lm")
        close_c = (x + w - 23, y + 19, 18, 18)
        draw.ellipse((P(close_c[0] - 9), P(close_c[1] - 9), P(close_c[0] + 9), P(close_c[1] + 9)), fill=pal["hover"])
        self._text(draw, P(close_c[0]), P(close_c[1] - 0.5), "×", self._font(13, k, bold=True), pal["tertiary"], anchor="mm")
        hits.append((close_c[0] - 11, close_c[1] - 11, close_c[0] + 11, close_c[1] + 11, "bubble_close", None))
        # body
        lines, _ = _bubble_text_lines(text, float(state.get("scale", 1.0)), w - 28.0)
        font = self._font(13.2, k, cjk=_has_cjk(text))
        line_h = P(19.0)
        ty = P(y + 35)
        color = pal["secondary"] if is_transcript else pal["primary"]
        for i, ln in enumerate(lines):
            forced = bool(bubble.get("forced_truncate")) and i == len(lines) - 1
            self._text(draw, P(x + 14), ty + i * line_h, ln[:520], font, color)

    def _draw_ink_drawer(self, img, draw, state, pal, x, y, w, h, P, k, hits) -> None:
        self._draw_glass_card(img, state, pal, x, y, w, h, UI_CARD_R, stroke=ACCENTS["indigo_hi"], stroke_alpha=150)
        draw = ImageDraw.Draw(img)
        f = self._font(12.0, k, bold=False)
        # row 1
        ry = y + 18
        self._draw_switch(draw, P, x + 14, ry, bool(state.get("draw_mode_active")), pal)
        self._text(draw, P(x + 58), P(ry + 9.5), "Draw on Screen (Alt+D)", f, pal["primary"], anchor="lm")
        hits.append((x + 14, ry - 5, x + 216, ry + 25, "toggle_draw", None))
        # segmented control
        seg = (x + w - 14 - 118, ry, 118, 28)
        self._draw_segmented(draw, P, seg, [("Pen", "pen"), ("Marker", "marker")], str(state.get("ink_tool") or "pen"), pal, "ink_tool:", hits)
        # swatches
        sw_start = seg[0] - 12 - 7 * 24 + 4
        for i, (name, rgb) in enumerate(INK_SWATCHES):
            cx = sw_start + i * 24
            cy = ry + 14
            selected = str(state.get("ink_color") or "coral") == name
            if selected:
                draw.ellipse((P(cx - 11), P(cy - 11), P(cx + 11), P(cy + 11)), outline=ACCENTS["indigo_hi"], width=max(1, P(1.7)))
            draw.ellipse((P(cx - 8.5), P(cy - 8.5), P(cx + 8.5), P(cy + 8.5)), fill=rgb, outline=(120, 120, 140, 160), width=max(1, P(0.8)))
            hits.append((cx - 12, cy - 12, cx + 12, cy + 12, "ink_color", name))
        # divider
        draw.line((P(x + 14), P(y + 62), P(x + w - 14), P(y + 62)), fill=pal["divider"], width=max(1, P(1)))
        # row 2
        ry2 = y + 80
        self._draw_switch(draw, P, x + 14, ry2, bool(state.get("route_captions")), pal)
        self._text(draw, P(x + 58), P(ry2 + 9.5), "Captions for Replies", f, pal["primary"], anchor="lm")
        hits.append((x + 14, ry2 - 5, x + 220, ry2 + 25, "toggle_captions", None))
        clear_btn = (x + w - 14 - 106, ry2 - 4, 106, 28)
        self._draw_secondary_button(draw, P, clear_btn, "Clear Ink", pal, self._font(11.8, k, bold=True), "clear_ink", hits)
        # little eraser icon on button
        ex, ey = clear_btn[0] + 22, clear_btn[1] + 14
        draw.line((P(ex - 4), P(ey + 4), P(ex + 4), P(ey - 4)), fill=pal["secondary"], width=max(1, P(1.4)))

    def _draw_api_drawer(self, img, draw, state, pal, x, y, w, h, P, k, layout, hits) -> None:
        self._draw_glass_card(img, state, pal, x, y, w, h, UI_CARD_R, stroke=ACCENTS["indigo_hi"], stroke_alpha=150)
        draw = ImageDraw.Draw(img)
        self._text(draw, P(x + 14), P(y + 19), "OPEN API CONFIGURATION", self._font(9.8, k, bold=True, mono=True), ACCENTS["indigo_hi"], anchor="lm")
        banner = str(state.get("api_banner") or "")
        if banner:
            bcol = ACCENTS["emerald"] if banner.lower().startswith("saved") else ACCENTS["rose"]
            self._text(draw, P(x + w - 44), P(y + 19), banner[:34], self._font(10.5, k, bold=True, cjk=_has_cjk(banner)), bcol, anchor="rm")
        self._text(draw, P(x + w - 20), P(y + 18), "×", self._font(14, k, bold=True), pal["tertiary"], anchor="mm")
        hits.append((x + w - 34, y + 4, x + w - 6, y + 32, "drawer_close", None))
        vals = state.get("api_values") or {}
        labels = [("llm_url", "LLM URL"), ("llm_model", "Model"), ("llm_key", "LLM Key")]
        f_lbl = self._font(11.0, k, bold=True)
        f_val = self._font(11.0, k, mono=False, cjk=True)
        for key, label in labels:
            r = layout.api_entries.get(key)
            if not r:
                continue
            self._text(draw, P(x + 14), P(r[1] + r[3] / 2), label, f_lbl, pal["secondary"], anchor="lm")
            # background field (Tk entry overlays in real runtime)
            draw.rounded_rectangle((P(r[0]), P(r[1]), P(r[0] + r[2]), P(r[1] + r[3])), P(6), fill=pal["field_bg"], outline=pal["field_border"], width=max(1, P(1)))
            if key not in state.get("api_skip_draw_values", set()):
                shown = str(vals.get(key, ""))
                if key == "llm_key":
                    shown = "••••••••••••" if vals.get("has_llm_key") else "sk-..."
                    f_val2 = self._font(11.0, k)
                else:
                    f_val2 = f_val
                self._text(draw, P(r[0] + 8), P(r[1] + r[3] / 2), shown[:64], f_val2, pal["tertiary"] if shown in ("sk-...",) else pal["primary"], anchor="lm")
            hits.append((r[0], r[1], r[0] + r[2], r[1] + r[3], "entry", key))
        # divider & speech section
        y_speech = y + 122
        draw.line((P(x + 14), P(y_speech), P(x + w - 14), P(y_speech)), fill=pal["divider"], width=max(1, P(1)))
        self._text(draw, P(x + 14), P(y_speech + 24), "SPEECH / ASR", self._font(9.5, k, bold=True, mono=True), pal["secondary"], anchor="lm")
        asr_mode = str(state.get("api_asr_mode") or "local")
        seg = (x + w - 14 - 196, y_speech + 10, 196, 27)
        self._draw_segmented(draw, P, seg, [("Built-in Local", "local"), ("Remote API", "http")], asr_mode, pal, "asr_mode:", hits)
        if asr_mode == "local":
            draw.ellipse((P(x + 24), P(y_speech + 62), P(x + 35), P(y_speech + 73)), fill=ACCENTS["emerald"])
            self._text(draw, P(x + 42), P(y_speech + 68), "On-device speech recognition", self._font(11.2, k, cjk=True), pal["secondary"], anchor="lm")
        else:
            for key, label in (("asr_url", "ASR URL"), ("asr_model", "ASR Model"), ("asr_key", "ASR Key")):
                r = layout.api_entries.get(key)
                if not r:
                    continue
                self._text(draw, P(x + 14), P(r[1] + r[3] / 2), label, f_lbl, pal["secondary"], anchor="lm")
                draw.rounded_rectangle((P(r[0]), P(r[1]), P(r[0] + r[2]), P(r[1] + r[3])), P(6), fill=pal["field_bg"], outline=pal["field_border"], width=max(1, P(1)))
                if key not in state.get("api_skip_draw_values", set()):
                    shown = str(vals.get(key, ""))
                    if key == "asr_key":
                        shown = "••••••••••••" if vals.get("has_asr_key") else "sk-..."
                    self._text(draw, P(r[0] + 8), P(r[1] + r[3] / 2), shown[:64], self._font(11.0, k, cjk=_has_cjk(shown)), pal["tertiary"] if shown == "sk-..." else pal["primary"], anchor="lm")
                hits.append((r[0], r[1], r[0] + r[2], r[1] + r[3], "entry", key))
        # footer
        fy = y + h - 38
        self._text(draw, P(x + 14), P(fy + 13), "All Settings...", self._font(11.5, k, bold=False), pal["secondary"], anchor="lm")
        hits.append((x + 6, fy - 2, x + 116, fy + 28, "settings", None))
        save_btn = (x + w - 14 - 112, fy, 112, 30)
        self._draw_primary_button(draw, P, save_btn, state.get("api_saving") and "Applying…" or "Save & Apply", self._font(11.8, k, bold=True), pal, "api_save", hits)

    def _draw_activity_drawer(self, img, draw, state, pal, x, y, w, h, P, k, hits) -> None:
        self._draw_glass_card(img, state, pal, x, y, w, h, UI_CARD_R, stroke=ACCENTS["indigo_hi"], stroke_alpha=150)
        draw = ImageDraw.Draw(img)
        tasks = state.get("tasks") or []
        active_title = state.get("active_task_title")
        header = "ACTIVE TASK" if active_title else "RECENT RUNS"
        self._text(draw, P(x + 14), P(y + 19), header, self._font(9.8, k, bold=True, mono=True), ACCENTS["indigo_hi"], anchor="lm")
        self._text(draw, P(x + w - 12), P(y + 18), "×", self._font(14, k, bold=True), pal["tertiary"], anchor="mm")
        hits.append((x + w - 34, y + 4, x + w - 6, y + 32, "drawer_close", None))
        # Full History / Quit header links
        self._text(draw, P(x + w - 34), P(y + 19), "Quit", self._font(11.0, k, bold=True), ACCENTS["rose"], anchor="rm")
        hits.append((x + w - 82, y + 5, x + w - 38, y + 32, "quit", None))
        self._text(draw, P(x + w - 94), P(y + 19), "Full History", self._font(11.0, k, bold=True), ACCENTS["indigo_hi"], anchor="rm")
        hits.append((x + w - 190, y + 5, x + w - 88, y + 32, "history", None))
        row_y = y + 40
        if active_title:
            self._text(draw, P(x + 34), P(row_y + 8), str(active_title)[:58], self._font(12.2, k, bold=True, cjk=True), pal["primary"], anchor="lm")
            # tiny spinner
            draw.arc((P(x + 14), P(row_y + 1), P(x + 28), P(row_y + 15)), 30, 300, fill=ACCENTS["sky"], width=max(1, P(1.8)))
            self._text(draw, P(x + w - 42), P(row_y + 8), "Stop", self._font(10.5, k, bold=True), ACCENTS["rose"], anchor="rm")
            hits.append((x + w - 76, row_y - 6, x + w - 10, row_y + 24, "action", None))
            notes = list(state.get("active_notes") or [])[-4:]
            ny = row_y + 30
            for note in notes:
                draw.ellipse((P(x + 15), P(ny - 2.5), P(x + 20), P(ny + 2.5)), fill=ACCENTS["sky"])
                self._text(draw, P(x + 26), P(ny), str(note)[:70], self._font(11.0, k, cjk=True), pal["secondary"], anchor="lm")
                ny += 19
        elif not tasks:
            self._text(draw, P(x + 14), P(row_y + 8), "No runs yet — speak or type below to get started.", self._font(11.6, k, cjk=True), pal["secondary"], anchor="lm")
        else:
            for i, t in enumerate(tasks[:4]):
                ty = row_y + 10 + 24 * i
                state_s = str(t.get("state", "done"))
                dot = ACCENTS["sky"] if t.get("is_active") else (ACCENTS["emerald"] if state_s == "done" else ACCENTS["rose"])
                draw.ellipse((P(x + 14), P(ty - 3), P(x + 20), P(ty + 3)), fill=dot)
                self._text(draw, P(x + 28), P(ty), str(t.get("title", ""))[:54], self._font(11.5, k, cjk=True), pal["primary"], anchor="lm")
                self._text(draw, P(x + w - 14), P(ty), str(t.get("age", "now")), self._font(10.0, k, mono=True), pal["tertiary"], anchor="rm")
        # footer shortcuts
        self._text(draw, P(x + 14), P(y + h - 15), "Ctrl+Space Voice · Alt+Space Show/Hide Bar · Esc×2 Pause", self._font(9.5, k, mono=True), pal["tertiary"], anchor="lm")

    # ------------------------------------------------------------------ bar
    def _draw_bar_contents(self, img, draw, state, pal, layout, P, k, hits) -> None:
        scale = float(state.get("scale", 1.0))
        # ---- Left live pill
        px, py, pw, ph = layout.pill
        live_on = bool(state.get("live_on"))
        phase = state.get("status") or {}
        label = str(phase.get("label") or "PAUSED").upper()[:12]
        info_col = _status_color(label)
        if live_on:
            draw.rounded_rectangle((P(px), P(py), P(px + pw), P(py + ph)), P(ph / 2), fill=(info_col[0], info_col[1], info_col[2], 42), outline=(info_col[0], info_col[1], info_col[2], 190), width=max(1, P(1.25)))
        else:
            draw.rounded_rectangle((P(px), P(py), P(px + pw), P(py + ph)), P(ph / 2), fill=pal["pill_off"], outline=pal["pill_off_border"], width=max(1, P(1.15)))
        # circle
        ccx, ccy = px + 21, py + ph / 2
        draw.ellipse((P(ccx - 15), P(ccy - 15), P(ccx + 15), P(ccy + 15)), fill=(info_col[0], info_col[1], info_col[2], 46) if live_on else pal["pill_off"])
        if live_on:
            # animated 4-bar waveform
            t = float(state.get("anim_t", 0.0))
            speaking = "hear" in label.lower() or "listen" in label.lower()
            bars_w = [0.55, 1.0, 0.82, 0.50]
            level = float(state.get("mic_level", 0.35))
            for i, bw in enumerate(bars_w):
                wave = 0.28 + 0.24 * abs(math.sin(t * (10.0 if speaking else 3.2) + i * 1.1))
                boost = min(1.0, level * 1.7 + (0.42 if speaking else 0.0))
                hgt = max(4.0, min(16.0, (wave + boost * 0.72) * bw * 16.0))
                bx = ccx + (i - 1.5) * 4.4
                draw.rounded_rectangle((P(bx - 1.2), P(ccy - hgt / 2), P(bx + 1.2), P(ccy + hgt / 2)), P(1.2), fill=info_col)
        else:
            # mic-off glyph
            mx, my = ccx, ccy
            draw.rounded_rectangle((P(mx - 3), P(my - 8), P(mx + 3), P(my + 1)), P(3), outline=pal["secondary"], width=max(1, P(1.4)))
            draw.arc((P(mx - 6), P(my - 4), P(mx + 6), P(my + 6)), 20, 160, fill=pal["secondary"], width=max(1, P(1.4)))
            draw.line((P(mx - 6), P(my + 10), P(mx + 6), P(my - 8)), fill=pal["secondary"], width=max(1, P(1.5)))
        text_col = info_col if live_on else pal["secondary"]
        self._text(draw, P(px + 42), P(py + ph / 2 + 0.5), label, self._font(9.6, k, bold=True, mono=True), text_col, anchor="lm")
        hits.append((px, py, px + pw, py + ph, "live", None))

        # ---- Right icons
        active_map = {
            "ink": state.get("drawer") == "ink" or state.get("draw_mode_active"),
            "api": state.get("drawer") == "api",
            "activity": state.get("drawer") == "activity",
            "settings": False,
        }
        for name, cx, cy in layout.icon_centers:
            active = bool(active_map.get(name))
            if active:
                draw.ellipse((P(cx - 13), P(cy - 13), P(cx + 13), P(cy + 13)), fill=(ACCENTS["indigo_hi"][0], ACCENTS["indigo_hi"][1], ACCENTS["indigo_hi"][2], 42))
            col = ACCENTS["indigo_hi"] if active else pal["secondary"]
            self._draw_icon(draw, P, name, cx, cy, col, k)
            hits.append((cx - 15, cy - 16, cx + 15, cy + 16, f"drawer_{name}" if name != "settings" else "settings", None))

        # ---- Divider
        bx, by, bw, bh = layout.bar
        inner_right = bx + bw - 9.0
        divider_x = inner_right - 124.0 - 10.0
        draw.line((P(divider_x), P(by + 16), P(divider_x), P(by + 36)), fill=pal["divider"], width=max(1, P(0.9)))

        # ---- Input text / placeholder (Tk Entry overlays only while focused)
        draft = str(state.get("draft_text") or "")
        entry_focused = bool(state.get("entry_focused"))
        if not entry_focused:
            ex, ey, ew, eh = layout.entry
            font = self._font(14.0, k, cjk=_has_cjk(draft))
            text = draft if draft else ("Ask MiniSkydive…" if state.get("task_active") else "Ask MiniSkydive, or just speak…")
            color = pal["primary"] if draft else pal["tertiary"]
            # trim tail to fit the input region
            max_wpx = P(ew) - P(2)
            while text and font.getlength(text) > max_wpx:
                text = text[:-2] + "…" if len(text) > 1 else ""
            draw.text((P(ex + 1), P(ey + eh / 2 + 0.5)), text, font=font, fill=color, anchor="lm")
        hits.append((layout.entry[0], layout.entry[1], layout.entry[0] + layout.entry[2], layout.entry[1] + layout.entry[3], "entry", None))

        # ---- Action button (send / stop)
        action = layout.action
        if action is not None:
            ax, ay, aw, ah = action
            if layout.action_kind == "stop":
                draw.rounded_rectangle((P(ax), P(ay), P(ax + aw), P(ay + ah)), P(15), fill=ACCENTS["rose"])
                draw.rounded_rectangle((P(ax + 12), P(ay + 11.5), P(ax + 19), P(ay + 18.5)), P(1.8), fill=(255, 255, 255))
                self._text(draw, P(ax + 38), P(ay + ah / 2), "Stop", self._font(11.4, k, bold=True), (255, 255, 255), anchor="mm")
                hits.append((ax - 2, ay - 4, ax + aw + 2, ay + ah + 4, "action", None))
            else:
                self._draw_send_button(img, draw, P, ax, ay, aw, hits)

        # ---- icons/brand tiny dot? (keep spotless like macOS)

    def _draw_send_button(self, img, draw, P, x, y, d, hits) -> None:
        gw = gh = max(1, P(d))
        grad = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
        px = grad.load()
        for yy in range(gh):
            for xx in range(gw):
                t = (xx + yy) / max(1, gw + gh - 2)
                px[xx, yy] = (int(99 + (34 - 99) * t), int(102 + (211 - 102) * t), int(241 + (238 - 241) * t), 255)
        mask = Image.new("L", grad.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, gw - 1, gh - 1), fill=255)
        grad.putalpha(mask)
        img.alpha_composite(grad, dest=(P(x), P(y)))
        # arrow up
        cx, cy = P(x + d / 2), P(y + d / 2)
        w = max(1, P(2.2))
        draw.line((cx, cy + P(4.5), cx, cy - P(4.5)), fill=(255, 255, 255), width=w)
        draw.line((cx - P(4), cy - P(0.5), cx, cy - P(4.5), cx + P(4), cy - P(0.5)), fill=(255, 255, 255), width=w, joint="curve")
        hits.append((x - 3, y - 4, x + d + 3, y + d + 4, "action", None))

    def _draw_icon(self, draw, P, name, cx, cy, col, k) -> None:
        w = max(1, P(1.5))
        if name == "ink":
            # paintbrush: slanted handle + tip
            draw.line((P(cx + 4), P(cy - 6), P(cx - 4), P(cy + 3)), fill=col, width=max(1, P(1.8)))
            draw.polygon([(P(cx - 4), P(cy + 3)), (P(cx - 8), P(cy + 7)), (P(cx - 2), P(cy + 7)), (P(cx + 1), P(cy + 4))], fill=col)
        elif name == "api":
            # key
            draw.ellipse((P(cx - 8), P(cy - 5), P(cx - 1), P(cy + 2)), outline=col, width=w)
            draw.line((P(cx - 2), P(cy + 1), P(cx + 7), P(cy + 7)), fill=col, width=w)
            draw.line((P(cx + 3), P(cy + 4), P(cx + 5), P(cy + 2)), fill=col, width=w)
        elif name == "activity":
            # list with bullets
            for i, yy in enumerate((-5, 0, 5)):
                draw.ellipse((P(cx - 7), P(cy + yy - 1.5), P(cx - 4), P(cy + yy + 1.5)), fill=col)
                draw.line((P(cx - 2), P(cy + yy), P(cx + 7), P(cy + yy)), fill=col, width=w)
        elif name == "settings":
            # gear: ring + 8 teeth
            draw.ellipse((P(cx - 5), P(cy - 5), P(cx + 5), P(cy + 5)), outline=col, width=w)
            for i in range(8):
                ang = i * math.pi / 4
                draw.line((P(cx + 5.5 * math.cos(ang)), P(cy + 5.5 * math.sin(ang)),
                           P(cx + 8.2 * math.cos(ang)), P(cy + 8.2 * math.sin(ang))), fill=col, width=max(1, P(1.6)))
            draw.ellipse((P(cx - 1.6), P(cy - 1.6), P(cx + 1.6), P(cy + 1.6)), fill=col)

    # ------------------------------------------------------------------ controls
    def _draw_switch(self, draw, P, x, y, on, pal) -> None:
        draw.rounded_rectangle((P(x), P(y), P(x + 34), P(y + 19)), P(9.5), fill=ACCENTS["indigo_hi"] if on else pal["switch_off"])
        kx = x + (17 if on else 2)
        draw.ellipse((P(kx), P(y + 2), P(kx + 15), P(y + 17)), fill=pal["thumb"])

    def _draw_segmented(self, draw, P, rect, options, selected, pal, action_prefix, hits) -> None:
        x, y, w, h = rect
        draw.rounded_rectangle((P(x), P(y), P(x + w), P(y + h)), P(7), fill=pal["switch_off"], outline=pal["field_border"], width=max(1, P(0.8)))
        n = max(1, len(options))
        seg_w = w / n
        for i, (label, value) in enumerate(options):
            sx = x + i * seg_w
            if value == selected:
                draw.rounded_rectangle((P(sx + 2), P(y + 2), P(sx + seg_w - 2), P(y + h - 2)), P(5.5), fill=ACCENTS["indigo_hi"])
            col = (255, 255, 255) if value == selected else pal["secondary"]
            draw.text((P(sx + seg_w / 2), P(y + h / 2)), label, font=_font_path(max(8, int(round(10.8 * P(1)))), True, "ui"), fill=col, anchor="mm")
            hits.append((sx, y, sx + seg_w, y + h, action_prefix + str(value), None))

    def _draw_secondary_button(self, draw, P, rect, text, pal, font, action, hits) -> None:
        x, y, w, h = rect
        draw.rounded_rectangle((P(x), P(y), P(x + w), P(y + h)), P(8), fill=pal["button_secondary"], outline=pal["button_secondary_border"], width=max(1, P(1)))
        draw.text((P(x + w / 2), P(y + h / 2)), text, font=font, fill=pal["primary"], anchor="mm")
        hits.append((x, y, x + w, y + h, action, None))

    def _draw_primary_button(self, draw, P, rect, text, font, pal, action, hits) -> None:
        x, y, w, h = rect
        # simple indigo→sky gradient via horizontal strips in a local image is overkill; use indigo fill
        draw.rounded_rectangle((P(x), P(y), P(x + w), P(y + h)), P(8), fill=ACCENTS["indigo_hi"])
        draw.text((P(x + w / 2), P(y + h / 2)), text, font=font, fill=(255, 255, 255), anchor="mm")
        hits.append((x, y, x + w, y + h, action, None))