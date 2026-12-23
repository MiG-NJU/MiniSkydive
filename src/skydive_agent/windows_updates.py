"""Read the stable release tag. Never run code or open arbitrary release links."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import __version__

REPO = "luckily268/MiniSkydive"
RELEASES = f"https://github.com/{REPO}/releases"


def version_tuple(tag: str) -> tuple[int, ...]:
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}", tag):
        raise ValueError("Unsupported release tag")
    return tuple(map(int, tag.removeprefix("v").split(".")))


def check_release() -> str | None:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/releases/latest",
        headers={"User-Agent": f"MiniSkydive/{__version__}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            data = json.loads(response.read(1024 * 1024))
        if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
            raise ValueError("Expected a stable release")
        tag = data.get("tag_name")
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 429):
            raise
        # Shared networks often exhaust GitHub's unauthenticated API quota.
        with urllib.request.urlopen(RELEASES + "/latest", timeout=6) as response:
            url = urlsplit(response.geturl())
        prefix = f"/{REPO}/releases/tag/"
        if url.scheme != "https" or url.hostname != "github.com" or not url.path.startswith(prefix):
            raise ValueError("Invalid release redirect")
        tag = url.path[len(prefix):]
    return tag if version_tuple(tag) > version_tuple(__version__) else None
