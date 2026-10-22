"""故事與完整對話的永久儲存（SQLite）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .llm import Message

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    chat_id TEXT NOT NULL,
    title TEXT NOT NULL,
    card TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    summarized_upto INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS stories_chat ON stories(chat_id);
CREATE TABLE IF NOT EXISTS active_story (
    chat_id TEXT PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id),
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_story ON messages(story_id, id);
CREATE TABLE IF NOT EXISTS players (
    chat_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
"""


@dataclass(frozen=True)
class Story:
    id: int
    chat_id: str
    title: str
    card: dict
    summary: str
    summarized_upto: int


class StoryStore:
    def __init__(self, path: Path | str):
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def _story(self, row) -> Story | None:
        if row is None:
            return None
        from .story import normalize_card

        return Story(row[0], row[1], row[2], normalize_card(json.loads(row[3])), row[4], row[5])

    _COLS = "id, chat_id, title, card, summary, summarized_upto"

    def create_story(self, chat_id: str, title: str, card: dict) -> Story:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO stories (chat_id, title, card, created_at) VALUES (?, ?, ?, ?)",
                (chat_id, title, json.dumps(card, ensure_ascii=False), time.time()),
            )
            self._db.execute(
                "INSERT OR REPLACE INTO active_story (chat_id, story_id) VALUES (?, ?)", (chat_id, cur.lastrowid)
            )
        return self.get(cur.lastrowid)

    def get(self, story_id: int) -> Story | None:
        with self._lock:
            row = self._db.execute(f"SELECT {self._COLS} FROM stories WHERE id = ?", (story_id,)).fetchone()
        return self._story(row)

    def active(self, chat_id: str) -> Story | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {', '.join('s.' + c for c in self._COLS.split(', '))} FROM stories s "
                "JOIN active_story a ON a.story_id = s.id WHERE a.chat_id = ?",
                (chat_id,),
            ).fetchone()
        return self._story(row)

    def list(self, chat_id: str) -> list[Story]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {self._COLS} FROM stories WHERE chat_id = ? ORDER BY id", (chat_id,)
            ).fetchall()
        return [self._story(r) for r in rows]

    def switch(self, chat_id: str, story_id: int) -> Story | None:
        story = self.get(story_id)
        if story is None or story.chat_id != chat_id:
            return None
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO active_story (chat_id, story_id) VALUES (?, ?)", (chat_id, story_id)
            )
        return story

    def add_messages(self, story_id: int, *msgs: Message) -> None:
        now = time.time()
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO messages (story_id, role, text, created_at) VALUES (?, ?, ?, ?)",
                [(story_id, m.role, m.text, now) for m in msgs],
            )

    def unsummarized(self, story: Story, limit: int) -> list[tuple[int, Message]]:
        """尚未併入前情提要的訊息，最多取最後 limit 則（舊到新）。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, role, text FROM messages WHERE story_id = ? AND id > ? ORDER BY id DESC LIMIT ?",
                (story.id, story.summarized_upto, limit),
            ).fetchall()
        return [(r[0], Message(r[1], r[2])) for r in reversed(rows)]

    def count_unsummarized(self, story: Story) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM messages WHERE story_id = ? AND id > ?", (story.id, story.summarized_upto)
            ).fetchone()[0]

    def update_summary(self, story_id: int, summary: str, upto: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE stories SET summary = ?, summarized_upto = ? WHERE id = ?", (summary, upto, story_id)
            )

    def update_card(self, story_id: int, card: dict) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE stories SET card = ? WHERE id = ?", (json.dumps(card, ensure_ascii=False), story_id)
            )

    def player_name(self, chat_id: str, user_id: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT name FROM players WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
            ).fetchone()
        return row[0] if row else None

    def set_player_name(self, chat_id: str, user_id: str, name: str | None) -> None:
        with self._lock, self._db:
            if name:
                self._db.execute(
                    "INSERT OR REPLACE INTO players (chat_id, user_id, name) VALUES (?, ?, ?)", (chat_id, user_id, name)
                )
            else:
                self._db.execute("DELETE FROM players WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
