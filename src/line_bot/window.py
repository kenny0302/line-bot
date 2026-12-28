"""context 視窗：這一輪模型看得到什麼，以及舊對話何時併入前情提要。

兩件事由同一組數字決定，所以放在一起：還沒併入前情提要的對話一定會送出去；快放不下時，
to_fold 會先要求把舊的併入提要，不會有對話兩邊都不在。
"""

import logging
import math
from collections.abc import Sequence
from dataclasses import replace

from . import records
from . import story as st
from .blocks import no_tags
from .llm import Message
from .store import Story

log = logging.getLogger(__name__)

STORY_START = "（故事開始）"
# 近期原文超過可用空間的 FOLD_AT 就併入前情提要，併到剩 KEEP；中間的差距讓它不必每輪都做，
# FOLD_AT 以上的空間留給背景整理期間的新對話，以及相關記憶
FOLD_AT = 0.6
KEEP = 0.3
# 至少留下最後一輪（玩家一句、回覆一段）的原文，/retry 改寫它時不會碰到提要與章節紀錄
LAST_TURN = 2


def estimate_tokens(text: str) -> int:
    """保守估計：中文約 1 字 1 token，英文會高估，寧可少送也不要超出 context。"""
    return len(text)


class ContextWindow:
    def __init__(self, history_turns: int, budget: int | None):
        """budget 是輸入可用的 token 數（Provider.input_budget）；None 表示不限。"""
        self._keep = history_turns * 2
        self._budget = budget

    def prompt(
        self, story: Story, recent: Sequence[Message], said: str, memories: Sequence[str], chapters: Sequence[str]
    ) -> tuple[str, list[Message]]:
        """回傳（system、messages）。recent 是全部還沒併入前情提要的對話，said 是玩家這一句。

        空間不夠時，先捨棄相關記憶與章節，再捨棄最舊的對話；said 一定保留。
        """
        system = st.system_prompt(story.card, story.summary)
        room = math.inf if self._budget is None else self._budget - sum(map(estimate_tokens, (system, STORY_START, said)))
        kept: list[Message] = []
        for m in reversed(recent):
            room -= estimate_tokens(m.text)
            if room < 0:
                # 只有前情提要一直整理失敗才會走到這裡
                log.warning("story %s：放不下，這一輪少送最舊的 %d 則對話", story.id, len(recent) - len(kept))
                break
            # 部署這項防護之前存下的話，和模型自己寫過的回覆，都可能帶著 < >
            kept.append(replace(m, text=str(no_tags(m.text))))
        history = [*reversed(kept), Message("user", st.with_memories(said, *_fit(memories, chapters, room)))]
        if history[0].role == "assistant":
            history.insert(0, Message("user", STORY_START))
        return system, history

    def to_fold(self, story: Story, backlog: Sequence[tuple[int, Message]]) -> list[tuple[int, Message]]:
        """現在該併入前情提要的對話（從最舊的開始）；還不必整理時是空的。

        backlog 是全部還沒併入的對話。積壓太多時一次只給摘要請求放得下的量，併完要再問一次。
        """
        sizes = [estimate_tokens(m.text) for _, m in backlog]
        retain = self._keep
        if self._budget is None:
            if len(backlog) <= self._keep * 2:
                return []
        else:
            room = self._budget - estimate_tokens(st.system_prompt(story.card, story.summary))
            if len(backlog) <= self._keep * 2 and sum(sizes) <= room * FOLD_AT:
                return []
            retain = min(self._keep, _count_within(reversed(sizes), room * KEEP))
        old = backlog[: max(len(backlog) - max(retain, LAST_TURN), 0)]
        if self._budget is None or not old:
            return list(old)
        fits = self._budget - estimate_tokens(records.summary_request(story.summary, []))
        return list(old[: max(_count_within((estimate_tokens(records.transcript([m])) + 2 for _, m in old), fits), 1)])


def _count_within(sizes, limit: float) -> int:
    """從頭開始，加起來不超過 limit 的有幾個。"""
    total = count = 0
    for size in sizes:
        total += size
        if total > limit:
            break
        count += 1
    return count


def _fit(memories: Sequence[str], chapters: Sequence[str], room: float) -> tuple[list[str], list[str]]:
    """依名次放進相關記憶，再放章節紀錄；放不下的略過。"""
    picked: tuple[list[str], list[str]] = ([], [])
    for items, into in zip((memories, chapters), picked, strict=True):
        for item in items:
            into.append(item)
            if estimate_tokens(st.with_memories("", *picked)) > room:
                into.pop()
    return picked
