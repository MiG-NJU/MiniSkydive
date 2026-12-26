"""Thread-owned Win32 hotkeys. Tk callbacks always run on the UI thread."""
import ctypes
from ctypes import wintypes
import queue
import string
import threading

DEFAULTS = {"voice": "Ctrl+Alt+Space", "bar": "Alt+Shift+Space", "draw": "Alt+Shift+D"}
_MODS = {"alt": 1, "ctrl": 2, "shift": 4}


def chord(text):
    parts = [s.strip().lower() for s in text.split("+")]
    keys = [s for s in parts if s not in _MODS]
    if len(keys) != 1 or len(set(parts)) != len(parts) or len(parts) < 2:
        raise ValueError("Use modifiers and one key")
    key = keys[0]
    if key == "space":
        vk = 32
    elif len(key) == 1 and key in string.ascii_lowercase + string.digits:
        vk = ord(key.upper())
    else:
        raise ValueError("Use Space, A-Z or 0-9")
    return sum(_MODS.get(s, 0) for s in parts), vk


def bind(mapping, register):
    combos = {action: chord(text) for action, text in mapping.items() if text.strip()}
    if len(set(combos.values())) != len(combos):
        raise ValueError("Duplicate shortcuts")
    active, conflicts = {}, []
    for index, (action, (mods, vk)) in enumerate(combos.items(), 1):
        if register(index, mods | 0x4000, vk):  # MOD_NOREPEAT
            active[index] = action
        else:
            conflicts.append(action)
    return active, conflicts


class Hotkeys:
    def __init__(self, app):
        self.app = app
        self.requests = queue.Queue()
        self.defaults = DEFAULTS.copy()
        if not hasattr(app, "_toggle_manual_ink"):
            self.defaults.pop("draw")
        saved = app._load_settings_fn().get("hotkeys")
        self.mapping = self.defaults.copy()
        if isinstance(saved, dict):
            self.mapping.update({k: saved[k] for k in self.defaults if isinstance(saved.get(k), str)})
        self.conflicts = []
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def _run(self):
        user = ctypes.WinDLL("user32")
        message = wintypes.MSG()

        def register(i, flags, vk):
            return user.RegisterHotKey(None, i, flags, vk)

        def release():
            for i in active:
                user.UnregisterHotKey(None, i)

        try:
            active, conflicts = bind(self.mapping, register)
        except ValueError:
            self.mapping = self.defaults.copy()
            active, conflicts = bind(self.mapping, register)
        self.conflicts = conflicts
        try:
            while not self.app.stop_flag.is_set():
                while user.PeekMessageW(ctypes.byref(message), None, 0x312, 0x312, 1):
                    action = active.get(message.wParam)
                    if action:
                        self.app.ui_queue.put(("ui_callback", lambda a=action: self.dispatch(a)))
                try:
                    mapping, result = self.requests.get(timeout=0.035)
                except queue.Empty:
                    continue
                release()
                try:
                    active, conflicts = bind(mapping, register)
                except ValueError:
                    active, conflicts = {}, ["invalid"]
                if conflicts:
                    release()
                    active, self.conflicts = bind(self.mapping, register)
                else:
                    self.mapping, self.conflicts = mapping, []
                result.put(conflicts)
        finally:
            release()

    def change(self, mapping):
        result = queue.Queue()
        self.requests.put((mapping, result))
        try:
            return result.get(timeout=1)
        except queue.Empty:
            return ["unavailable"]

    def dispatch(self, action):
        app = self.app
        # A modal editor owns Tk input. A second full-screen input layer here
        # would intercept desktop clicks while the editor receives the events.
        if app.root.grab_current() is not None:
            return
        if action == "voice":
            app._toggle_mic()
        elif action == "draw":
            app._toggle_manual_ink()
        elif action == "bar":
            if app.root.state() == "withdrawn":
                app.root.deiconify()
                app.root.lift()
            else:
                app._close_drawer()
                if app._reply_win:
                    app._reply_win.withdraw()
                app.root.withdraw()

    def editor(self):
        app = self.app
        t, sp = app._t, app._sp
        win = app._window(t("hk_edit"), 450, 254, owner=app._settings_win)
        body = app._frame(win)
        body.pack(fill="both", expand=True, padx=sp(20), pady=sp(15))
        form = app._panel(body)
        fields = {}
        for action, value in self.mapping.items():
            row = app._row(form, "hk_" + action, 43)
            fields[action] = app.tk.StringVar(win, value)
            app._entry(row, action, width=182, variable=fields[action])
        notice = app._label(body, size=12, color="secondary", anchor="w", justify="left", wraplength=sp(404))
        notice.configure(text=t("hk_hint"))
        notice.pack(anchor="w", padx=sp(3), pady=(sp(10), 0))

        def reset():
            for key in fields:
                fields[key].set(self.defaults[key])
            notice.configure(text=t("hk_hint"), fg=app.p["secondary"])

        def save():
            # A disabled shortcut must never strand a hidden bar.
            if app.root.state() == "withdrawn":
                app.root.deiconify()
            previous = self.mapping
            mapping = {k: v.get().strip() for k, v in fields.items()}
            errors = self.change(mapping)
            if errors:
                conflicts = ", ".join(t("hk_" + k) for k in errors if k in mapping)
                notice.configure(text=t("hk_conflict") + " " + conflicts, fg=app.p["amber"])
            elif (app._save_settings_fn({"hotkeys": mapping}) is False
                  or app._load_settings_fn().get("hotkeys") != mapping):
                self.change(previous)
                notice.configure(text=t("hk_failed"), fg=app.p["amber"])
            else:
                win.destroy()
                app._draw_settings()

        footer = app._frame(body)
        footer.pack(side="bottom", fill="x")
        app._button(footer, t("hk_reset"), reset, kind="link").pack(side="left")
        app._button(footer, t("hk_apply"), save, kind="primary").pack(side="right")
        app._button(footer, t("btn_close"), win.destroy).pack(side="right", padx=sp(8))
        win.bind("<Escape>", lambda _: win.destroy())
        win.bind("<Return>", lambda event: save() if event.widget.winfo_class() == "Entry" else None)
        win.deiconify()
        win.lift()
        win.grab_set()
        win.focus_set()
