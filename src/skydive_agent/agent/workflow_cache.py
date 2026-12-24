"""Local algorithmic acceleration: workflow replay cache (no model calls).

Idea
----
Model latency is fixed (~0.45 s per round-trip on DeepSeek cloud even with
thinking disabled), so the only way to go substantially faster locally is to
need *fewer* model round-trips. This module adds a purely local, self-learning
memo layer:

1. Every task that finishes cleanly is recorded as a compact *workflow*: the
   normalized goal text, a tiny grayscale fingerprint of the starting and the
   finishing screen, and the exact ordered list of pointer/keyboard actions.
2. When the user repeats the same instruction on a visually identical screen,
   the cached action chain is replayed locally (dispatch cost only) and the
   result is verified by fingerprinting the final screen. Only if the final
   screen matches the recorded final screen is the task reported complete;
   otherwise the entry is invalidated and the normal model loop takes over
   from the current screen state.
3. Irreversible / destructive goals (delete, pay, submit, close, ...) are
   never cached and never replayed.

A replay hit needs **zero** model round-trips.
"""

from __future__ import annotations

import base64
import difflib
import io
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

try:  # Pillow + numpy are core dependencies of MiniSkydive; guard for minimal envs.
    import numpy as np
    from PIL import Image
except Exception:  # pragma: no cover - only hit in stripped test environments
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]

THUMB_W, THUMB_H = 32, 18

# Goals that may be repeated by replay. Anything that can destroy data, spend
# money, or send/commit externally is excluded — replaying those twice is worse
# than paying one extra model round-trip.
_UNSAFE_GOAL_RE = re.compile(
    r"(删除|删掉|移除|清空|格式化|卸载|关机|重启|注销|退出|关闭|提交|发送|支付|付款|购买|下单|充值|转账|"
    r"确认付款|确认删除|delete|remove|erase|format|uninstall|shutdown|reboot|log\s*out|quit|"
    r"close|submit|send|pay|purchase|checkout|transfer)",
    re.IGNORECASE,
)

_STRIP_RE = re.compile(r"[\s\u3000，。！？、,.!?;；:：\"'“”‘’（）()\[\]【】《》<>]+")

# Compact fingerprint mask: ignore the menu-bar clock row and the floating HUD area
# (same regions the runtime's visual diff masks), so those never block a hit.
_MASK_ROW_TOP = True


def normalize_goal(text: str) -> str:
    """Normalize a user instruction for stable comparison (case/space/punctuation-insensitive)."""
    return _STRIP_RE.sub("", (text or "").strip().lower())


def is_replayable_goal(text: str) -> bool:
    t = (text or "").strip()
    if len(normalize_goal(t)) < 2:
        return False
    return not _UNSAFE_GOAL_RE.search(t)


def default_workflow_cache_path(runs_root: str | Path) -> Path:
    """Store the cache inside the active history runs directory (per-install, never committed)."""
    return Path(runs_root).expanduser().resolve() / "workflow_cache.json"


def _mask(diff: "np.ndarray") -> "np.ndarray":
    """Zero out volatile screen regions (menu-bar clock, floating HUD)."""
    h, w = diff.shape
    diff = diff.copy()
    if _MASK_ROW_TOP:
        diff[0, :] = 0
    diff[int(h * 0.76) :, int(w * 0.22) : int(w * 0.78)] = 0
    return diff


class WorkflowCache:
    """Persistent LRU cache of successful task workflows keyed by goal + screen fingerprint."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_entries: int = 64,
        goal_similarity: float = 0.92,
        start_min_similarity: float = 0.93,
        final_min_similarity: float = 0.88,
        max_actions: int = 60,
    ) -> None:
        self.path = Path(path).expanduser()
        self.max_entries = max(1, int(max_entries))
        self.goal_similarity = float(goal_similarity)
        self.start_min_similarity = float(start_min_similarity)
        self.final_min_similarity = float(final_min_similarity)
        self.max_actions = max(1, int(max_actions))
        self._lock = threading.RLock()
        self._entries: list[dict[str, Any]] = []
        self._load()

    # ------------------------------------------------------------ fingerprints
    @staticmethod
    def thumb(jpeg_bytes: bytes | None) -> "np.ndarray | None":
        if not jpeg_bytes or np is None or Image is None:
            return None
        try:
            with Image.open(io.BytesIO(jpeg_bytes)) as im:
                small = im.convert("L").resize((THUMB_W, THUMB_H), Image.Resampling.BILINEAR)
                return np.asarray(small, dtype=np.uint8).copy()
        except Exception:
            return None

    @staticmethod
    def _encode(arr: "np.ndarray") -> str:
        return base64.b64encode(arr.astype(np.uint8).tobytes()).decode("ascii")

    @staticmethod
    def _decode(b64: str | None) -> "np.ndarray | None":
        if not b64 or np is None:
            return None
        try:
            raw = base64.b64decode(b64)
            if len(raw) != THUMB_W * THUMB_H:
                return None
            return np.frombuffer(raw, dtype=np.uint8).reshape((THUMB_H, THUMB_W)).astype(np.uint8)
        except Exception:
            return None

    @classmethod
    def similarity(cls, a: Any, b: Any) -> float:
        """Visual similarity in [0, 1] between two thumbs (arrays or base64 strings)."""
        if np is None:
            return 0.0
        aa = cls._decode(a) if isinstance(a, str) else a
        bb = cls._decode(b) if isinstance(b, str) else b
        if aa is None or bb is None or aa.shape != bb.shape:
            return 0.0
        diff = _mask(np.abs(aa.astype(np.int16) - bb.astype(np.int16)))
        mask = np.ones(diff.shape, dtype=bool)
        h, w = diff.shape
        if _MASK_ROW_TOP:
            mask[0, :] = False
        mask[int(h * 0.76) :, int(w * 0.22) : int(w * 0.78)] = False
        denom = max(1, int(mask.sum()))
        changed = float(np.count_nonzero(diff[mask] >= 14)) / float(denom)
        return max(0.0, 1.0 - changed)

    @classmethod
    def frame_similarity(cls, thumb_or_b64: Any, frame_jpeg: bytes | None) -> float:
        other = cls.thumb(frame_jpeg)
        if other is None:
            return 0.0
        return cls.similarity(thumb_or_b64, other)

    # ------------------------------------------------------------------ lookup
    def _goal_match(self, a: str, b: str) -> bool:
        if not a or not b:
            return False
        if a == b:
            return True
        # Short goals ("打开计算器") must not fuzzy-match a different neighbouring app.
        if min(len(a), len(b)) < 4:
            return False
        return difflib.SequenceMatcher(None, a, b).ratio() >= self.goal_similarity

    def lookup(self, goal: str, start_jpeg: bytes | None) -> dict[str, Any] | None:
        """Return the best replayable entry for `goal` on the current screen, or None."""
        if np is None or not is_replayable_goal(goal):
            return None
        gk = normalize_goal(goal)
        start_thumb = self.thumb(start_jpeg)
        if start_thumb is None:
            return None
        with self._lock:
            best: tuple[float, dict[str, Any]] | None = None
            for entry in self._entries:
                if not self._goal_match(gk, str(entry.get("goal_key", ""))):
                    continue
                actions = entry.get("actions") or []
                if not actions:
                    continue
                sim = self.similarity(entry.get("start_thumb"), start_thumb)
                if sim < self.start_min_similarity:
                    continue
                if best is None or sim > best[0]:
                    best = (sim, entry)
            if best is None:
                return None
            sim, entry = best
            return {
                "id": entry.get("id"),
                "goal": entry.get("goal", goal),
                "goal_key": entry.get("goal_key", gk),
                "actions": [dict(a) for a in entry.get("actions", [])],
                "start_thumb": entry.get("start_thumb"),
                "final_thumb": entry.get("final_thumb"),
                "start_similarity": sim,
            }

    def mark_hit(self, entry_id: str | None) -> None:
        if not entry_id:
            return
        with self._lock:
            for entry in self._entries:
                if entry.get("id") == entry_id:
                    entry["hits"] = int(entry.get("hits", 0)) + 1
                    entry["last_used_at"] = time.time()
                    self._save()
                    return

    def invalidate(self, entry_id: str | None) -> None:
        if not entry_id:
            return
        with self._lock:
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.get("id") != entry_id]
            if len(self._entries) != before:
                self._save()

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._entries]

    # ------------------------------------------------------------------ record
    def record(
        self,
        goal: str,
        actions: list[dict[str, Any]],
        start_jpeg: bytes | None,
        final_jpeg: bytes | None,
    ) -> dict[str, Any] | None:
        """Store (or refresh) a successful workflow. Returns the stored entry, or None if skipped."""
        if np is None or not actions or not is_replayable_goal(goal):
            return None
        start_thumb = self.thumb(start_jpeg)
        final_thumb = self.thumb(final_jpeg)
        if start_thumb is None or final_thumb is None:
            return None
        gk = normalize_goal(goal)
        clean: list[dict[str, Any]] = []
        for act in actions[: self.max_actions]:
            verb = str(act.get("verb", "")).strip().lower()
            if not verb:
                continue
            args = act.get("args") or {}
            clean.append({"verb": verb, "args": dict(args), "raw": str(act.get("raw") or verb)})
        if not clean:
            return None
        entry = {
            "id": f"{abs(hash((gk, time.time_ns()))) & 0xFFFFFFFFFFFFFFFF:016x}",
            "goal": goal.strip(),
            "goal_key": gk,
            "start_thumb": self._encode(start_thumb),
            "final_thumb": self._encode(final_thumb),
            "actions": clean,
            "hits": 0,
            "created_at": time.time(),
            "last_used_at": time.time(),
        }
        with self._lock:
            # Refresh an existing equivalent workflow instead of duplicating it.
            self._entries = [
                e
                for e in self._entries
                if not (
                    self._goal_match(gk, str(e.get("goal_key", "")))
                    and self.similarity(e.get("start_thumb"), start_thumb) >= self.start_min_similarity
                )
            ]
            self._entries.append(entry)
            self._entries.sort(key=lambda e: float(e.get("last_used_at", 0)))
            if len(self._entries) > self.max_entries:
                self._entries = self._entries[-self.max_entries :]
            self._save()
        return entry

    # ------------------------------------------------------------------- io
    def _load(self) -> None:
        try:
            if not self.path.is_file():
                return
            data = json.loads(self.path.read_text(encoding="utf-8"))
            raw = data.get("entries") if isinstance(data, dict) else data
            if isinstance(raw, list):
                self._entries = [e for e in raw if isinstance(e, dict) and e.get("actions")]
        except Exception:
            self._entries = []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            payload = {"version": 1, "entries": self._entries}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass
