"""Internal helper: hold one XDG Desktop Portal ScreenCast session open and forward JPEG frames.

`portal_screencast.py` spawns this file with a Python interpreter that provides PyGObject
(`/usr/bin/python3` on GNOME desktops, since the app venv has no `gi`). The portal binds a
session to the D-Bus connection that created it, so the handshake, the session handle and the
GStreamer reader must all live in one long-lived process.

stdout protocol::

    PORTAL_OK node=<pipewire-node-id>\\n
    <raw concatenated JPEG frames>

On failure a single ``PORTAL_ERROR <code> <message>\\n`` line is written and the process exits
with that code (3 = PyGObject missing, 4 = portal call failed, 5 = no stream / GStreamer died,
6 = the user cancelled the sharing dialog).
"""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"

EXIT_NO_GI = 3
EXIT_PORTAL = 4
EXIT_STREAM = 5
EXIT_CANCELLED = 6

CAPTURE_FPS = 4
JPEG_QUALITY = 80
START_TIMEOUT_ENV = "MINISKYDIVE_PORTAL_TIMEOUT"


def _restore_token_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "miniskydive" / "portal_screencast_token"


def _load_restore_token() -> str:
    """Return the token GNOME handed out last time, so the sharing dialog can be skipped."""
    try:
        return _restore_token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _save_restore_token(token: str) -> None:
    if not token:
        return
    path = _restore_token_path()
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(token + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        sys.stderr.write(f"could not persist the screencast restore token: {exc}\n")
        sys.stderr.flush()


def _clear_restore_token() -> None:
    try:
        _restore_token_path().unlink(missing_ok=True)
    except OSError:
        pass


class _Abort(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _emit_error(code: int, message: str) -> None:
    text = (message or "unknown error").strip()
    sys.stderr.write(text + "\n")
    sys.stderr.flush()
    first = text.splitlines()[0][:400] if text else "unknown error"
    try:
        os.write(1, f"PORTAL_ERROR {code} {first}\n".encode("utf-8", "replace"))
    except OSError:
        pass


def _call_request(conn, GLib, Gio, method: str, params, token: str, timeout_s: float) -> dict:
    """Call one ScreenCast method and block until its ``Request.Response`` signal arrives."""
    state: dict = {}

    def on_response(_conn, _sender, path, _iface, _signal, parameters) -> None:
        if token not in str(path) or "code" in state:
            return
        code, results = parameters.unpack()
        state["code"] = int(code)
        state["results"] = results or {}

    sub = conn.signal_subscribe(
        PORTAL_BUS, REQUEST_IFACE, "Response", None, None, Gio.DBusSignalFlags.NONE, on_response
    )
    try:
        reply = conn.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            SCREENCAST_IFACE,
            method,
            params,
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            int(max(timeout_s, 1.0) * 1000),
            None,
        )
        request_path = reply.unpack()[0]
        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + timeout_s
        while "code" not in state:
            ctx.iteration(False)
            if time.monotonic() > deadline:
                raise _Abort(EXIT_PORTAL, f"{method}: no response for {request_path} within {timeout_s:.0f}s")
            time.sleep(0.005)
    finally:
        conn.signal_unsubscribe(sub)

    code = state.get("code")
    if code == 1:
        raise _Abort(EXIT_CANCELLED, f"{method}: the screen-sharing dialog was cancelled")
    if code != 0:
        raise _Abort(EXIT_PORTAL, f"{method}: portal response code {code}")
    return state["results"]


def _open_session(conn, GLib, Gio, *, restore: bool = True) -> tuple[str, int]:
    """Create session, pick one monitor, wait for the user to approve, return (session, node)."""
    base = f"miniskydive_{os.getpid()}"
    create_token = f"{base}_create"
    results = _call_request(
        conn,
        GLib,
        Gio,
        "CreateSession",
        GLib.Variant(
            "(a{sv})",
            (
                {
                    "handle_token": GLib.Variant("s", create_token),
                    "session_handle_token": GLib.Variant("s", f"{base}_session"),
                },
            ),
        ),
        create_token,
        10.0,
    )
    session = str(results.get("session_handle") or "")
    if not session:
        raise _Abort(EXIT_PORTAL, "CreateSession returned no session handle")

    select_token = f"{base}_select"
    select_options = {
        "handle_token": GLib.Variant("s", select_token),
        "types": GLib.Variant("u", 1),  # MONITOR
        "multiple": GLib.Variant("b", False),
        "cursor_mode": GLib.Variant("u", 1),  # embedded in the frame
        "persist_mode": GLib.Variant("u", 2),  # keep the grant across app restarts
    }
    restore_token = _load_restore_token() if restore else ""
    if restore_token:
        # ScreenCast v5: a token from a previous run lets GNOME restore the same source silently.
        select_options["restore_token"] = GLib.Variant("s", restore_token)
    _call_request(
        conn,
        GLib,
        Gio,
        "SelectSources",
        GLib.Variant("(oa{sv})", (session, select_options)),
        select_token,
        20.0,
    )

    start_token = f"{base}_start"
    try:
        timeout = float(os.environ.get(START_TIMEOUT_ENV, "180"))
    except ValueError:
        timeout = 180.0
    if restore_token:
        sys.stderr.write("restoring the previous screen-sharing permission\n")
    else:
        sys.stderr.write("waiting for the GNOME screen-sharing dialog to be approved\n")
    sys.stderr.flush()
    results = _call_request(
        conn,
        GLib,
        Gio,
        "Start",
        GLib.Variant("(osa{sv})", (session, "", {"handle_token": GLib.Variant("s", start_token)})),
        start_token,
        timeout,
    )
    token = str(results.get("restore_token") or "")
    _save_restore_token(token)
    sys.stderr.write("screencast permission persisted for the next run\n" if token else "no restore token was issued\n")
    sys.stderr.flush()
    streams = results.get("streams") or []
    if not streams:
        raise _Abort(EXIT_STREAM, "Start returned no streams")
    return session, int(streams[0][0])


def _pipewire_fd(conn, GLib, Gio, session: str) -> int | None:
    """Ask the portal for its PipeWire socket; falls back to the default daemon socket."""
    try:
        fd_list = Gio.UnixFDList.new()
        reply, out_fds = conn.call_with_unix_fd_list_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            SCREENCAST_IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session, {})),
            GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE,
            10000,
            fd_list,
            None,
        )
        index = int(reply.unpack()[0])
        fd = int(out_fds.get(index))
        os.set_inheritable(fd, True)
        return fd
    except Exception as exc:  # noqa: BLE001 - the portal fd is optional
        sys.stderr.write(f"OpenPipeWireRemote unavailable, using the default socket: {exc}\n")
        sys.stderr.flush()
        return None


def _start_gst(node: int, fd: int | None) -> subprocess.Popen:
    args = ["gst-launch-1.0", "-q", "pipewiresrc", f"path={node}"]
    pass_fds: tuple[int, ...] = ()
    if fd is not None:
        args.append(f"fd={fd}")
        pass_fds = (fd,)
    args += [
        "do-timestamp=true",
        "!",
        "videorate",
        "!",
        f"video/x-raw,framerate={CAPTURE_FPS}/1",
        "!",
        "videoconvert",
        "!",
        "jpegenc",
        f"quality={JPEG_QUALITY}",
        "!",
        "fdsink",
        "fd=1",
    ]
    return subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=pass_fds,
    )


def main() -> int:
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception as exc:  # noqa: BLE001
        _emit_error(EXIT_NO_GI, f"PyGObject Gio bindings unavailable: {exc}")
        return EXIT_NO_GI

    stop = threading.Event()

    def _on_signal(*_args) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    conn = None
    session = ""
    proc = None
    stderr_tail: deque[str] = deque(maxlen=20)
    try:
        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        try:
            session, node = _open_session(conn, GLib, Gio)
        except _Abort as exc:
            # A stale token (password change, monitor change, ...) must not block capture:
            # drop it and ask for the screen once more.
            if exc.code != EXIT_PORTAL or not _load_restore_token():
                raise
            sys.stderr.write("stored screencast restore token was rejected; asking for the screen again\n")
            sys.stderr.flush()
            _clear_restore_token()
            session, node = _open_session(conn, GLib, Gio, restore=False)
        pipewire_fd = _pipewire_fd(conn, GLib, Gio, session)
        try:
            proc = _start_gst(node, pipewire_fd)
        finally:
            if pipewire_fd is not None:
                os.close(pipewire_fd)  # the child owns its own copy
        os.write(1, f"PORTAL_OK node={node}\n".encode())

        def _drain_stderr(fd: int) -> None:
            pending = b""
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    return
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    stderr_tail.append(line.decode("utf-8", "replace").rstrip())

        def _forward_stdout(fd: int) -> None:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    return
                try:
                    os.write(1, chunk)
                except OSError:
                    stop.set()
                    return

        # Raw fd reads only: buffered readers owned by daemon threads are not safe to hold
        # across interpreter shutdown, and stdin EOF is how the parent asks us to stop.
        for fd_target in ((proc.stderr.fileno(), _drain_stderr), (proc.stdout.fileno(), _forward_stdout)):
            threading.Thread(target=fd_target[1], args=(fd_target[0],), daemon=True).start()

        while not stop.is_set() and proc.poll() is None:
            try:
                readable, _, _ = select.select([0], [], [], 0.2)
                if readable and not os.read(0, 4096):
                    break
            except OSError:
                break
        if proc.poll() not in (None, 0) and not stop.is_set():
            detail = stderr_tail[-1] if stderr_tail else f"exit code {proc.returncode}"
            raise _Abort(EXIT_STREAM, f"gst-launch-1.0 failed: {detail}")
        return 0
    except _Abort as exc:
        _emit_error(exc.code, str(exc))
        return exc.code
    except Exception as exc:  # noqa: BLE001
        _emit_error(EXIT_PORTAL, f"portal screencast failed: {exc}")
        return EXIT_PORTAL
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        if conn is not None and session:
            try:
                conn.call_sync(
                    PORTAL_BUS,
                    session,
                    SESSION_IFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                )
            except Exception:  # noqa: BLE001 - best effort cleanup
                pass


if __name__ == "__main__":
    sys.exit(main())
