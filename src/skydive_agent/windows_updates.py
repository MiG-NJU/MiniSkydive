"""Check stable releases and fetch the Windows installer from this repository."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Callable
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import httpx

from . import __version__

REPO = "luckily268/MiniSkydive"
RELEASES = f"https://github.com/{REPO}/releases"
SETUP = "MiniSkydive-Windows-x64-Setup.exe"
MAX_BYTES = 512 * 1024 * 1024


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


def _check_asset_url(request: httpx.Request) -> None:
    url = urlsplit(str(request.url))
    if url.scheme != "https" or url.netloc not in {
        "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
    }:
        raise ValueError("Unexpected release redirect")


def _asset_client() -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=30, event_hooks={"request": [_check_asset_url]},
                        headers={"User-Agent": f"MiniSkydive/{__version__}", "Accept-Encoding": "identity"})


def verified(path: Path, digest: str) -> bool:
    if not path.is_file() or path.is_symlink() or not 0 < path.stat().st_size <= MAX_BYTES:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def download_setup(tag: str, cache: Path, progress: Callable[[str], None]) -> tuple[Path, str]:
    if version_tuple(tag) <= version_tuple(__version__):
        raise ValueError("Expected a newer stable version")
    base = f"{RELEASES}/download/{tag}/"
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / "MiniSkydive-Windows-x64.exe"
    digest = None
    with _asset_client() as client, tempfile.TemporaryDirectory(dir=cache) as folder:
        tmp = Path(folder) / "setup.part"
        for attempt in range(6):
            try:
                if digest is None:
                    with client.stream("GET", base + "SHA256SUMS.txt") as sums:
                        sums.raise_for_status()
                        raw = next(sums.iter_bytes(8193), b"")
                    matches = re.findall(rf"^([0-9a-f]{{64}})  {re.escape(SETUP)}\r?$", raw.decode("ascii"), re.M)
                    if len(raw) > 8192 or len(matches) != 1:
                        raise ValueError("Invalid installer checksum list")
                    digest = matches[0]
                    if verified(dest, digest):
                        return dest, digest
                offset = tmp.stat().st_size if tmp.exists() else 0
                headers = {"Range": f"bytes={offset}-"} if offset else {}
                with client.stream("GET", base + SETUP, headers=headers) as response:
                    response.raise_for_status()
                    size = int(response.headers.get("Content-Length") or 0)
                    if response.status_code == 200:
                        offset = 0  # Server ignored Range. Start over.
                    elif response.status_code == 206 and offset:
                        size += offset
                        if response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}":
                            raise ValueError("Unexpected download range")
                    else:
                        raise ValueError("Unexpected response")
                    if not offset < size <= MAX_BYTES:
                        raise ValueError("Invalid installer size")
                    with tmp.open("ab" if offset else "wb") as out:
                        last = -1
                        for chunk in response.iter_bytes(256 * 1024):
                            if out.tell() + len(chunk) > size:
                                raise ValueError("Oversized installer")
                            out.write(chunk)
                            percent = out.tell() * 100 // size
                            if last != percent:
                                progress(f"下载中 {percent}%")
                                last = percent
                        if out.tell() != size:
                            raise ConnectionError("Incomplete download")
                break
            except (OSError, httpx.HTTPError):
                if attempt == 5:
                    raise ConnectionError("Unable to download update") from None
                progress("下载中断，正在重试…")
                time.sleep(attempt + 1)
        progress("正在校验…")
        if not verified(tmp, digest):
            raise ValueError("Installer checksum mismatch")
        tmp.replace(dest)
        return dest, digest
