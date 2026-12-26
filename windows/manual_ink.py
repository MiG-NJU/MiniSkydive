"""Manual ink lives on its own desktop layer, independent of server ink and expiry."""
import ctypes
from dataclasses import dataclass

if __package__:
    from . import ui_theme as theme
    from .ui_components import _bind_click, _set_image
else:
    import ui_theme as theme
    from ui_components import _bind_click, _set_image


def desktop_bounds(metric):
    return tuple(metric(index) for index in (76, 77, 78, 79))


@dataclass
class Stroke:
    tool: str
    color: str
    width: int
    points: list[int]

    def extend(self, x, y):
        if self.tool in ("pen", "marker"):
            self.points.extend((x, y))
        else:
            self.points[2:] = [x, y]


def draw(canvas, stroke):
    pts = stroke.points
    width = stroke.width
    if stroke.tool in ("box", "circle"):
        create = canvas.create_rectangle if stroke.tool == "box" else canvas.create_oval
        return create(*pts, outline=stroke.color, width=width)
    options = {"fill": stroke.color, "width": width, "capstyle": "round", "joinstyle": "round"}
    if stroke.tool == "marker":
        options.update(width=width * 5, stipple="gray50")
    elif stroke.tool == "arrow":
        options.update(arrow="last", arrowshape=(4 * width, 5 * width, 2 * width))
    return canvas.create_line(*pts, **options)


class InkBoard:
    def __init__(self, app):
        self.app = app
        tk = app.tk
        self.history = []
        self.current = None
        self.active = False
        self.tool = tk.StringVar(app.root, "pen")
        self.width = tk.IntVar(app.root, 4)
        self.color = tk.StringVar(app.root, "#ef4444")
        self.layer = tk.Toplevel(app.root)
        self.shield = tk.Toplevel(app.root)
        self.toolbar = app._floating_window()
        self.layer.protocol("WM_DELETE_WINDOW", self.close)
        self.shield.protocol("WM_DELETE_WINDOW", self.pause)
        for win in (self.layer, self.shield, self.toolbar):
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.bind("<Escape>", lambda _: self.pause())
        self.layer.attributes("-transparentcolor", "#010203")
        self.canvas = tk.Canvas(self.layer, bg="#010203", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        # A separate, barely visible window accepts input over the transparent pixels.
        # Withdrawing it restores normal desktop clicks without discarding the drawing.
        self.shield.attributes("-alpha", 0.01)
        self.shield.configure(cursor="crosshair", bg="black")
        self.shield.bind("<ButtonPress-1>", self.begin)
        self.shield.bind("<B1-Motion>", self.motion)
        self.shield.bind("<ButtonRelease-1>", self.end)
        self.shield.bind("<Button-3>", lambda _: self.pause())
        self.shield.bind("<Control-z>", lambda _: self.undo())
        # An owned toolbar stays above the capture surface even after a click
        # activates that surface. A one-time lift alone does not guarantee this.
        self.toolbar.bind("<Control-z>", lambda _: self.undo())
        self.toolbar.protocol("WM_DELETE_WINDOW", self.close)
        self._style = None
        self._build_toolbar()

    def _build_toolbar(self):
        app, bar = self.app, self.toolbar
        sp, p, t = app._sp, app.p, app._t
        self._style = (app.theme_pref, app._lang(), app._appearance)
        for child in bar.winfo_children():
            child.destroy()
        panel = app._panel(bar, 21, surface="bar_bg", inset=10, top=8)
        row = app._frame(panel)
        row.pack()
        self.choices = []

        def divider(parent):
            app.tk.Frame(parent, height=sp(20), width=1, bg=p["border"]).pack(side="left", padx=sp(7))

        def choice(var, value, size, glyph=None):
            label = app._label(row)
            label.pack(side="left", padx=sp(1))
            h = sp(32)
            title = None
            if glyph and app.screen_w >= sp(930 if app._lang() == "zh-CN" else 1050):
                title = app._type(t("ink_" + glyph), 12, p["fg"])
                size += title.width + sp(9)

            def paint(hover=False):
                selected = var.get() == value
                bg = p["bar_bg"]
                fill = p["blue"] if selected and glyph else p["hover"] if hover else bg
                image = theme.rounded(size, h, h // 2, fill, background=bg)
                if glyph:
                    fg = "#ffffff" if selected else p["fg"]
                    icon = theme.render_icon(glyph, sp(17), fg)
                    x = sp(9) if title else (size - icon.width) // 2
                    image.alpha_composite(icon, (x, (h - icon.height) // 2))
                    if title:
                        text = app._type(t("ink_" + glyph), 12, fg)
                        image.alpha_composite(text, (x + icon.width + sp(4), (h - text.height) // 2))
                else:
                    if selected:
                        ring = theme.rounded(sp(23), sp(23), sp(12), bg, edge=p["fg"])
                        image.alpha_composite(ring, ((size - ring.width) // 2, (h - ring.height) // 2))
                    diameter = sp(16 if var is self.color else value + 1)
                    dot = theme.rounded(diameter, diameter, diameter // 2, value if var is self.color else p["fg"])
                    image.alpha_composite(dot, ((size - diameter) // 2, (h - diameter) // 2))
                _set_image(label, image)

            def select():
                var.set(value)
                for _, redraw in self.choices:
                    redraw()

            _bind_click(label, select)
            label.bind("<Enter>", lambda _: paint(True))
            label.bind("<Leave>", lambda _: paint())
            label.bind("<FocusIn>", lambda _: paint(True))
            label.bind("<FocusOut>", lambda _: paint())
            self.choices.append((label, paint))
            paint()

        for tool in ("pen", "marker", "arrow", "box", "circle"):
            choice(self.tool, tool, sp(32), tool)
        divider(row)
        for color in ("#ef4444", "#facc15", "#22c55e", "#2563eb", "#a855f7"):
            choice(self.color, color, sp(25))
        divider(row)
        for width in (2, 4, 8, 12):
            choice(self.width, width, sp(25))
        actions = row
        if app.screen_w < sp(740 if app._lang() == "zh-CN" else 820):
            actions = app._frame(panel)
            actions.pack(pady=(sp(6), 0))
        else:
            divider(actions)
        for key, fn, kind in (("ink_undo", self.undo, "quiet"), ("ink_erase", self.clear, "quiet"),
                              ("ink_pass", self.pause, "secondary"), ("ink_done", self.close, "primary")):
            app._button(actions, t(key), fn, kind=kind).pack(side="left", padx=sp(2))

    def show(self):
        if self._style != (self.app.theme_pref, self.app._lang(), self.app._appearance):
            self._build_toolbar()
        user = ctypes.windll.user32
        x, y, w, h = desktop_bounds(user.GetSystemMetrics)
        for win in (self.layer, self.shield):
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.deiconify()
            win.update_idletasks()
            win.lift()
        self.app._set_click_through(self.app._hwnd_of(self.layer))
        self.active = True
        self.toolbar.update_idletasks()
        left = max(0, (self.app.screen_w - self.toolbar.winfo_reqwidth()) // 2)
        self.toolbar.geometry(f"+{left}+24")
        self.toolbar.deiconify()
        self.toolbar.update_idletasks()
        # Tk ignores wm transient for override-redirect windows on Windows.
        # GWLP_HWNDPARENT sets an owner (not a child) for a top-level HWND.
        native = ctypes.WinDLL("user32", use_last_error=True)
        setter = getattr(native, "SetWindowLongPtrW", native.SetWindowLongW)
        setter.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        setter.restype = ctypes.c_ssize_t
        setter(self.app._hwnd_of(self.toolbar), -8, self.app._hwnd_of(self.shield))
        self.shield.focus_force()
        self.toolbar.lift()

    def begin(self, event):
        self.current = Stroke(self.tool.get(), self.color.get(), self.width.get(), [event.x, event.y])
        self.current.extend(event.x + 1, event.y)
        self.history.append(draw(self.canvas, self.current))
        if len(self.history) > 500:
            self.canvas.delete(self.history.pop(0))

    def motion(self, event):
        if self.current and self.current.points[-2:] != [event.x, event.y]:
            self.current.extend(event.x, event.y)
            self.canvas.coords(self.history[-1], *self.current.points)

    def end(self, event):
        self.motion(event)
        self.current = None

    def undo(self):
        self.current = None
        if self.history:
            self.canvas.delete(self.history.pop())

    def clear(self):
        self.current = None
        self.canvas.delete("all")
        self.history.clear()

    def pause(self):
        self.current = None
        self.active = False
        self.toolbar.withdraw()
        self.shield.withdraw()

    def close(self):
        self.pause()
        self.clear()
        self.layer.withdraw()
