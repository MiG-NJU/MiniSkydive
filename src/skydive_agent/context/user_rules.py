"""Persistent local user preferences and forbidden-action rules (#258).

Stores structured user rules atomically on disk (`user_rules.json`), rejects
secret/credential-shaped entries, supports explicit voice/text rule commands
(`记住：...`, `Remember: ...`), and formats a deterministic prompt block for
Message 0 (Permanent Immutable Prefix) so rules survive restarts and repeated
hysteresis compactions without breaking KV-cache hits when unchanged.
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = 1
MAX_RULES = 50
MAX_RULE_LEN = 240
MAX_STORE_BYTES = 64 * 1024
RuleKind = Literal["preference", "forbid"]

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_FORBID_CUE_RE = re.compile(
    r"(?:不要|别|禁止|严禁|切勿|不允许|不可|千万别|绝不|"
    r"\b(?:never|do\s+not|don't|forbid(?:den)?|prohibit(?:ed)?|must\s+not|avoid)\b)",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"data:image/[a-z0-9.+-]+;base64,", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
        r"glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
        r"AIza[0-9A-Za-z_-]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16})\b"
    ),
    re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/-]{10,}", re.IGNORECASE),
    re.compile(
        r"\b(?:password|passwd|passcode|api[_-]?key|access[_-]?token|refresh[_-]?token|"
        r"client[_-]?secret|private[_-]?key|secret[_-]?key|auth[_-]?token|cookie)\s*[:=]\s*\S{3,}",
        re.IGNORECASE,
    ),
    re.compile(r"(?:密码|口令|密钥|令牌)\s*[:：=是]\s*\S{3,}"),
)

_ADD_RULE_PATTERNS = (
    re.compile(r"^(?:请\s*)?(?:记住|记一下|添加规则|新增规则)\s*[:：,，]\s*(.+)$"),
    re.compile(r"^(?:请\s*)?记住(以后.+)$"),
    re.compile(r"^(?:please\s+)?(?:remember|save\s+rule|add\s+rule)\s*[:：,]\s*(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?remember\s+that\s+(.+)$", re.IGNORECASE),
)
_DELETE_RULE_PATTERNS = (
    re.compile(r"^(?:请\s*)?(?:忘记规则|删除规则|取消规则|忘掉规则)\s*[:：,，]?\s*(.+)$"),
    re.compile(r"^(?:please\s+)?(?:forget|delete|remove)\s+rule\s*[:：,]?\s*(.+)$", re.IGNORECASE),
)
_CLEAR_RULES_RE = re.compile(
    r"^(?:(?:请\s*)?(?:清空|清除|删除)(?:所有|全部)(?:持久)?(?:记忆|规则)[。.!！]?|"
    r"(?:please\s+)?(?:clear|delete|forget)\s+all\s+(?:saved\s+)?(?:rules|preferences)[.!]*)$",
    re.IGNORECASE,
)
_LIST_RULES_RE = re.compile(
    r"^(?:(?:请\s*)?(?:查看|列出)(?:所有|全部)?(?:持久)?(?:记忆|规则)[？?。.!！]?|"
    r"(?:please\s+)?(?:list|show)\s+(?:all\s+)?(?:saved\s+)?(?:rules|preferences)[?!.]*)$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def clean_rule_text(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = _CONTROL_CHAR_RE.sub("", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:MAX_RULE_LEN]


def contains_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)


def infer_rule_kind(text: str, explicit: str | None = None) -> RuleKind:
    if explicit in ("forbid", "preference"):
        return explicit  # type: ignore[return-value]
    return "forbid" if _FORBID_CUE_RE.search(text) else "preference"


def _norm_key(text: str) -> str:
    return re.sub(r"[\s。.!！,，;；]+", " ", text).strip().lower()


@dataclass(frozen=True)
class UserRule:
    id: str
    text: str
    kind: RuleKind
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuleCommand:
    action: Literal["add", "delete", "clear", "list"]
    text: str = ""
    kind: RuleKind | None = None


def parse_rule_command(text: str) -> RuleCommand | None:
    """Parse explicit user rule management commands without hijacking ordinary requests."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped or len(stripped) > MAX_RULE_LEN + 32:
        return None
    if _CLEAR_RULES_RE.match(stripped):
        return RuleCommand(action="clear")
    if _LIST_RULES_RE.match(stripped):
        return RuleCommand(action="list")
    for pat in _DELETE_RULE_PATTERNS:
        m = pat.match(stripped)
        if m:
            payload = clean_rule_text(m.group(1)).rstrip("。.!！")
            if payload:
                return RuleCommand(action="delete", text=payload)
            return None
    for pat in _ADD_RULE_PATTERNS:
        m = pat.match(stripped)
        if m:
            payload = clean_rule_text(m.group(1))
            if payload:
                return RuleCommand(action="add", text=payload, kind=infer_rule_kind(payload))
            return None
    return None


class UserRulesStore:
    """Thread-safe atomic JSON store for persistent user preferences and forbidden rules."""

    def __init__(self, path: str | Path, *, max_rules: int = MAX_RULES) -> None:
        self.path = Path(path)
        self.max_rules = max(1, min(int(max_rules), MAX_RULES))
        self._lock = threading.Lock()
        self._rules: list[UserRule] = []
        self._load_locked()

    def _load_locked(self) -> None:
        if not self.path.exists():
            self._rules = []
            return
        try:
            if self.path.is_symlink() or not self.path.is_file():
                self._rules = []
                return
            if self.path.stat().st_size > MAX_STORE_BYTES:
                self._rules = []
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self._rules = []
            return
        if not isinstance(raw, dict) or raw.get("version") != SCHEMA_VERSION:
            self._rules = []
            return
        items = raw.get("rules")
        if not isinstance(items, list):
            self._rules = []
            return
        loaded: list[UserRule] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            text = clean_rule_text(item.get("text", ""))
            if not text or contains_secret(text):
                continue
            key = _norm_key(text)
            if not key or key in seen:
                continue
            seen.add(key)
            rid = str(item.get("id") or "").strip()
            if not rid or len(rid) > 64:
                rid = f"rule_{uuid.uuid4().hex[:10]}"
            kind = infer_rule_kind(text, item.get("kind"))
            created = str(item.get("created_at") or _utc_now_iso())
            updated = str(item.get("updated_at") or created)
            loaded.append(UserRule(id=rid, text=text, kind=kind, created_at=created, updated_at=updated))
            if len(loaded) >= self.max_rules:
                break
        self._rules = loaded

    def _save_locked(self) -> None:
        payload = {
            "version": SCHEMA_VERSION,
            "rules": [r.to_dict() for r in self._rules],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if len(serialized.encode("utf-8")) > MAX_STORE_BYTES:
            raise ValueError("User rules store exceeds maximum size limit.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.is_symlink():
            raise ValueError("Refusing to write user rules through a symlink.")
        tmp = self.path.parent / f".{self.path.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_text(serialized, encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            raise

    def list_rules(self) -> list[UserRule]:
        with self._lock:
            return list(self._rules)

    def add_rule(self, text: str, *, kind: str | None = None) -> tuple[UserRule, bool]:
        """Add or idempotently update an existing rule. Returns `(rule, created)`."""
        cleaned = clean_rule_text(text)
        if not cleaned:
            raise ValueError("Rule text cannot be empty.")
        if contains_secret(cleaned):
            raise ValueError("Rule text appears to contain a secret or credential and was rejected.")
        resolved_kind = infer_rule_kind(cleaned, kind)
        key = _norm_key(cleaned)
        now = _utc_now_iso()
        with self._lock:
            for idx, existing in enumerate(self._rules):
                if _norm_key(existing.text) == key:
                    updated = UserRule(
                        id=existing.id,
                        text=cleaned,
                        kind=resolved_kind,
                        created_at=existing.created_at,
                        updated_at=now,
                    )
                    self._rules[idx] = updated
                    self._save_locked()
                    return updated, False
            if len(self._rules) >= self.max_rules:
                raise ValueError(f"Maximum of {self.max_rules} persistent rules reached.")
            rule = UserRule(
                id=f"rule_{uuid.uuid4().hex[:10]}",
                text=cleaned,
                kind=resolved_kind,
                created_at=now,
                updated_at=now,
            )
            self._rules.append(rule)
            self._save_locked()
            return rule, True

    def update_rule(
        self,
        rule_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
    ) -> UserRule | None:
        rid = str(rule_id or "").strip()
        if not rid:
            return None
        with self._lock:
            idx = next((i for i, r in enumerate(self._rules) if r.id == rid), None)
            if idx is None:
                return None
            existing = self._rules[idx]
            next_text = clean_rule_text(text) if text is not None else existing.text
            if not next_text:
                raise ValueError("Rule text cannot be empty.")
            if contains_secret(next_text):
                raise ValueError("Rule text appears to contain a secret or credential and was rejected.")
            next_key = _norm_key(next_text)
            for other_idx, other in enumerate(self._rules):
                if other_idx != idx and _norm_key(other.text) == next_key:
                    raise ValueError("A rule with the same text already exists.")
            next_kind = infer_rule_kind(next_text, kind if kind is not None else existing.kind)
            updated = UserRule(
                id=existing.id,
                text=next_text,
                kind=next_kind,
                created_at=existing.created_at,
                updated_at=_utc_now_iso(),
            )
            self._rules[idx] = updated
            self._save_locked()
            return updated

    def delete_rule(self, rule_id: str) -> bool:
        rid = str(rule_id or "").strip()
        if not rid:
            return False
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.id != rid]
            if len(self._rules) == before:
                return False
            self._save_locked()
            return True

    def delete_by_query(self, query: str) -> list[UserRule]:
        """Delete rules matching a rule ID or case-insensitive substring/exact text."""
        needle = _norm_key(clean_rule_text(query))
        if not needle:
            return []
        with self._lock:
            removed: list[UserRule] = []
            kept: list[UserRule] = []
            for r in self._rules:
                if r.id == query.strip() or needle in _norm_key(r.text):
                    removed.append(r)
                else:
                    kept.append(r)
            if removed:
                self._rules = kept
                self._save_locked()
            return removed

    def clear(self) -> int:
        with self._lock:
            count = len(self._rules)
            self._rules = []
            self._save_locked()
            return count

    def format_for_system_prompt(self) -> str:
        """Render a deterministic prompt block for Message 0, or empty string if no rules exist."""
        rules = self.list_rules()
        if not rules:
            return ""
        forbids = [r for r in rules if r.kind == "forbid"]
        prefs = [r for r in rules if r.kind != "forbid"]
        lines = [
            "## Persistent User Rules & Preferences (ALWAYS OBEY)",
            "The user explicitly saved the following long-term rules across sessions. "
            "Respect every forbidden rule strictly unless the user explicitly overrides it in the current request.",
        ]
        if forbids:
            lines.append("Forbidden actions (DO NOT violate):")
            for r in forbids:
                lines.append(f"- [FORBID] {r.text}")
        if prefs:
            lines.append("User preferences:")
            for r in prefs:
                lines.append(f"- [PREFERENCE] {r.text}")
        return "\n".join(lines)
