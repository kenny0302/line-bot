"""故事與完整對話的永久儲存（SQLite）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .card import Card
from .llm import Message

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    chat_id TEXT NOT NULL,
    title TEXT NOT NULL,
    card TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    summarized_upto INTEGER NOT NULL DEFAULT 0,
    memorized_upto INTEGER NOT NULL DEFAULT 0,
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
    -- 把這則回覆拍成影片之後的場景（JSON）
    stage TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_story ON messages(story_id, id);
CREATE TABLE IF NOT EXISTS players (
    chat_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS videos (
    day TEXT PRIMARY KEY,
    made INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class Story:
    id: int
    chat_id: str
    title: str
    card: Card
    summary: str
    # 已併入前情提要的最後一則訊息 id
    summarized_upto: int
    # 已整理進長期記憶的最後一則訊息 id
    memorized_upto: int = 0


class StoryStore:
    def __init__(self, path: Path | str):
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._upgrade()
        self._lock = threading.Lock()
        # 訊息 id 不重複使用：刪掉最後一輪後若沿用舊 id，背景整理的進度會以為新的那輪已經處理過
        self._last_id = self._db.execute(
            "SELECT MAX(COALESCE((SELECT MAX(id) FROM messages), 0), "
            "COALESCE((SELECT MAX(MAX(summarized_upto, memorized_upto)) FROM stories), 0))"
        ).fetchone()[0]

    def _upgrade(self) -> None:
        def columns(table: str) -> set[str]:
            return {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}

        if "stage" not in columns("messages"):
            with self._db:
                self._db.execute("ALTER TABLE messages ADD COLUMN stage TEXT NOT NULL DEFAULT ''")
        if "memorized_upto" in columns("stories"):
            return
        with self._db:
            self._db.execute("ALTER TABLE stories ADD COLUMN memorized_upto INTEGER NOT NULL DEFAULT 0")
            # 升級前的對話當時已經整理過，從現有的最後一則之後開始記
            self._db.execute(
                "UPDATE stories SET memorized_upto = "
                "COALESCE((SELECT MAX(id) FROM messages WHERE story_id = stories.id), 0)"
            )

    def _story(self, row) -> Story | None:
        if row is None:
            return None
        return Story(row[0], row[1], row[2], Card.from_dict(json.loads(row[3])), row[4], row[5], row[6])

    _COLS = "id, chat_id, title, card, summary, summarized_upto, memorized_upto"

    def _insert_message(self, story_id: int, role: str, text: str, now: float) -> int:
        """在目前的交易裡寫入一則訊息，回傳 id；呼叫端要持有 _lock 並開好交易。"""
        self._last_id += 1
        self._db.execute(
            "INSERT INTO messages (id, story_id, role, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (self._last_id, story_id, role, text, now),
        )
        return self._last_id

    def _insert_story(self, chat_id: str, title: str, card: Card) -> int:
        """在目前的交易裡建立故事、設為進行中、寫入開場白；呼叫端要持有 _lock 並開好交易。"""
        now = time.time()
        story_id = self._db.execute(
            "INSERT INTO stories (chat_id, title, card, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, title, json.dumps(card.to_dict(), ensure_ascii=False), now),
        ).lastrowid
        self._db.execute("INSERT OR REPLACE INTO active_story (chat_id, story_id) VALUES (?, ?)", (chat_id, story_id))
        if card.opening_scene:
            self._insert_message(story_id, "assistant", card.opening_scene, now)
        return story_id

    def claim_video(self, day: str, limit: int) -> bool:
        """占用這一天的一支影片額度（所有聊天共用）；用完時回傳 False。"""
        with self._lock, self._db:
            claimed = self._db.execute(
                "INSERT INTO videos (day, made) VALUES (?, 1) "
                "ON CONFLICT (day) DO UPDATE SET made = made + 1 WHERE made < ?",
                (day, limit),
            )
            return claimed.rowcount == 1

    def release_video(self, day: str) -> None:
        """這次沒有花錢拍影片：退回 claim_video 占用的額度。"""
        with self._lock, self._db:
            self._db.execute("UPDATE videos SET made = made - 1 WHERE day = ? AND made > 0", (day,))

    def start(self, chat_id: str, card: Card) -> Story:
        """開一個新故事並設為這個聊天空間進行中的故事；開場白算第一則訊息。"""
        with self._lock, self._db:
            story_id = self._insert_story(chat_id, card.title, card)
        return self.get(story_id)

    def restart(self, story: Story) -> Story:
        """用同一份設定開新故事，並刪除舊的那份與它的所有對話；兩件事在同一個交易裡完成。
        先建新的再刪舊的，id 不會被重用。長期記憶在記憶層另外清。"""
        # 早期 /new 的設定可能沒有標題（標題只存在 title 欄位），重開時補上
        card = replace(story.card, title=story.card.title or story.title)
        with self._lock, self._db:
            story_id = self._insert_story(story.chat_id, story.title, card)
            self._db.execute("DELETE FROM messages WHERE story_id = ?", (story.id,))
            self._db.execute("DELETE FROM active_story WHERE story_id = ?", (story.id,))
            self._db.execute("DELETE FROM stories WHERE id = ?", (story.id,))
        return self.get(story_id)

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

    def record_turn(self, story_id: int, said: str, answer: str) -> int:
        """存下一輪：玩家的話與回覆。回傳玩家那句的訊息 id。"""
        now = time.time()
        with self._lock, self._db:
            user_id = self._insert_message(story_id, "user", said, now)
            self._insert_message(story_id, "assistant", answer, now)
        return user_id

    def delete_from(self, story_id: int, message_id: int) -> None:
        """刪除 message_id 起的對話。"""
        with self._lock, self._db:
            self._db.execute("DELETE FROM messages WHERE story_id = ? AND id >= ?", (story_id, message_id))

    def count_messages(self, story_id: int) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM messages WHERE story_id = ?", (story_id,)).fetchone()[0]

    def active_with_recent(self, chat_id: str) -> tuple[Story | None, list[tuple[int, Message]]]:
        """進行中的故事，與它還沒併入前情提要的全部訊息（舊到新）。
        兩者在同一個時間點讀出：背景剛好更新前情提要時，提要與近期訊息不會錯開而漏掉一段。"""
        with self._lock:
            row = self._db.execute(
                f"SELECT {', '.join('s.' + c for c in self._COLS.split(', '))} FROM stories s "
                "JOIN active_story a ON a.story_id = s.id WHERE a.chat_id = ?",
                (chat_id,),
            ).fetchone()
            if row is None:
                return None, []
            rows = self._db.execute(
                "SELECT id, role, text FROM messages WHERE story_id = ? AND id > ? ORDER BY id",
                (row[0], row[5]),
            ).fetchall()
        return self._story(row), [(r[0], Message(r[1], r[2])) for r in rows]

    def unsummarized(self, story_id: int) -> list[tuple[int, Message]]:
        """尚未併入前情提要的訊息（舊到新）。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT m.id, m.role, m.text FROM messages m JOIN stories s ON s.id = m.story_id "
                "WHERE m.story_id = ? AND m.id > s.summarized_upto ORDER BY m.id",
                (story_id,),
            ).fetchall()
        return [(r[0], Message(r[1], r[2])) for r in rows]

    def update_summary(self, story_id: int, summary: str, upto: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE stories SET summary = ?, summarized_upto = ? WHERE id = ?", (summary, upto, story_id)
            )

    def unmemorized(self, story_id: int, limit: int) -> list[tuple[int, Message]]:
        """還沒整理進長期記憶的訊息，從最舊的開始取 limit 則。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT m.id, m.role, m.text FROM messages m JOIN stories s ON s.id = m.story_id "
                "WHERE m.story_id = ? AND m.id > s.memorized_upto ORDER BY m.id LIMIT ?",
                (story_id, limit),
            ).fetchall()
        return [(r[0], Message(r[1], r[2])) for r in rows]

    def before(self, story_id: int, message_id: int, limit: int) -> list[Message]:
        """message_id 之前的最後 limit 則對話（舊到新）。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT role, text FROM messages WHERE story_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (story_id, message_id, limit),
            ).fetchall()
        return [Message(*r) for r in reversed(rows)]

    def update_memorized(self, story_id: int, upto: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE stories SET memorized_upto = ? WHERE id = ?", (upto, story_id))

    def rewind_memorized(self, story_id: int, upto: int) -> None:
        """讓 upto 之後的訊息重新整理進長期記憶（內容被取代時）；進度只會往回，不會往前。"""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE stories SET memorized_upto = MIN(memorized_upto, ?) WHERE id = ?", (upto, story_id)
            )

    def replace_reply(self, message_id: int, text: str) -> None:
        """原地改寫一則訊息（重新生成的回覆），id 與順序不變。"""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE messages SET text = ?, stage = '', created_at = ? WHERE id = ?", (text, time.time(), message_id)
            )

    def pending_memory(self) -> list[tuple[str, int]]:
        """還有對話沒整理進長期記憶的故事：（chat_id、story_id）。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT s.chat_id, s.id FROM stories s WHERE EXISTS "
                "(SELECT 1 FROM messages m WHERE m.story_id = s.id AND m.id > s.memorized_upto) ORDER BY s.id"
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def update_card(self, story_id: int, card: Card) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE stories SET card = ? WHERE id = ?", (json.dumps(card.to_dict(), ensure_ascii=False), story_id)
            )

    def stage_before(self, story_id: int, message_id: int) -> dict | None:
        """message_id 之前最後一次拍片的場景（JSON）；沒有時是 None。"""
        with self._lock:
            row = self._db.execute(
                "SELECT stage FROM messages WHERE story_id = ? AND id < ? AND stage != '' ORDER BY id DESC LIMIT 1",
                (story_id, message_id),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def set_stage(self, message_id: int, text: str, stage: dict) -> None:
        """記下把這則回覆拍成影片之後的場景；內容已經不是 text（被收回或換掉）時什麼都不做。"""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE messages SET stage = ? WHERE id = ? AND text = ?",
                (json.dumps(stage, ensure_ascii=False), message_id, text),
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
