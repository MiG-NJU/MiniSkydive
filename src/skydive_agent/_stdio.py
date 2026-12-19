"""Keep human-facing Windows log output from breaking a live task."""
import sys


def configure_windows_stdout() -> None:
    """Preserve existing log encoding but escape unrepresentable characters."""
    if sys.platform != "win32":
        return
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    # Redirected Python stdout can be GBK and strict; Unicode ASR or model
    # text must not raise inside a task. Don't re-encode an existing log.
    # Respect an explicit non-strict policy or a host-managed stream.
    if callable(reconfigure) and getattr(sys.stdout, "errors", None) == "strict":
        reconfigure(errors="backslashreplace")
