"""Run the native cat and a simulated task without opening the microphone."""
import sys
from pathlib import Path

from companion import Preview, preview_root


def main():
    exe = Path(__file__).resolve().parent / "keycat" / "MiniSkydivePet.exe"
    if not exe.is_file():
        print(f"Missing native renderer: {exe}", file=sys.stderr)
        return 1
    root = preview_root()
    root.withdraw()
    preview = Preview(root)
    view = preview.view
    view.chat.sound = False
    started = False
    failed = False

    def watch():
        nonlocal started, failed
        if not view.native:
            failed = True
            print("Native renderer stopped before preview closed.", file=sys.stderr)
            root.destroy()
            return
        if view.native.ready and not started:
            started = True
            print("Native pet ready. Press Ctrl+C in this console to quit.", flush=True)
            view.open_mic()  # Preview uses a synthetic wave only.
            root.after(1200, play)
        root.after(100, watch)

    def play():
        if not view.chat.active and view.live:
            view.chat.begin("桌宠离线演示")
            view.pet.begin()
            preview.submit("桌宠离线演示")

    root.after(100, watch)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        root.destroy()
    return int(failed or not started)


if __name__ == "__main__":
    raise SystemExit(main())
