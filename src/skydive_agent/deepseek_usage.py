"""Local DeepSeek counters. Store only a key fingerprint and daily totals."""
import hashlib
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path


def totals(token, increment=None):
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config") / "MiniSkydive"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(token.strip().encode()).hexdigest()
    day = date.today().isoformat()
    with closing(sqlite3.connect(folder / "deepseek_usage.sqlite3", timeout=1)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS daily (key_id TEXT, day TEXT, requests INTEGER,"
                   " tokens INTEGER, PRIMARY KEY(key_id, day))")
        if increment is not None:
            db.execute("INSERT INTO daily VALUES (?, ?, 1, ?) ON CONFLICT(key_id, day) DO UPDATE "
                       "SET requests=requests+1, tokens=tokens+excluded.tokens", (key, day, increment))
        return db.execute("SELECT requests, tokens FROM daily WHERE key_id=? AND day=?",
                          (key, day)).fetchone() or (0, 0)


def record(token, usage):
    count = usage.get("total_tokens")
    if token and type(count) is int and count >= 0:
        try:
            totals(token, count)
        except (OSError, sqlite3.Error):
            pass  # A locked or unavailable statistics file must not interrupt the agent.
