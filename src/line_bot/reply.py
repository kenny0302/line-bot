"""寫一段劇情回覆：找回相關的記憶、組提示詞、邊生成邊送出，失敗時說明原因。"""

import logging
from collections.abc import Callable, Sequence
from itertools import zip_longest

from .llm import Message, Provider, Refused
from .memory import LongTermMemory
from .script import CONTINUE, Beat, parse_script
from .store import Story
from .story import proper_names
from .turn import Cancelled, Turn
from .window import ContextWindow
from .zh import traditional_stream

log = logging.getLogger(__name__)

# 每輪附上的相關記憶條數、章節紀錄則數
MEMORY_LIMIT = 12
CHAPTER_LIMIT = 2
# 搜尋記憶時附上上一段回覆結尾的字數
QUERY_CONTEXT = 200
# 串流在送出任何段落前失敗時的總嘗試次數
STREAM_ATTEMPTS = 2

type Emit = Callable[[list[Beat]], None]


class _Interrupted(Exception):
    """串流中途失敗且已送出部分段落。"""


class ReplyWriter:
    """不存檔，也不改故事：寫好的回覆要不要算數由呼叫者決定。"""

    def __init__(self, llm: Provider, memory: LongTermMemory, window: ContextWindow):
        self.llm, self._memory, self._window = llm, memory, window

    def write(
        self, story: Story, recent: Sequence[Message], said: str, emit: Emit | None, turn: Turn, *, query: str | None = None
    ) -> tuple[str | None, list[Beat]]:
        """回覆玩家的 said；recent 是 said 之前還沒摘要的對話，query 是拿來找記憶的字，沒給就用 said。

        成功回傳（完整回覆、還沒送出的段落），有 emit 時寫好一段就先送一段。失敗回傳（None、給玩家看的說明）；
        turn 被取消時是（None、空的）。
        """
        memories, chapters = self._recall(story, _queries(said if query is None else query, recent))
        system, history = self._window.prompt(story, recent, said, memories, chapters)
        # 簡轉繁時不能改的名字
        keep = proper_names(story.card, [*recent, Message("user", said)])
        try:
            answer, beats = self._stream(system, history, story.card.names(), keep, emit, turn)
        except Cancelled:
            return None, []
        except _Interrupted:
            return None, [Beat(None, "（回覆中斷了，這段不會記錄，請再傳一次）")]
        except Refused:
            return None, [Beat(None, "（這段劇情我沒辦法寫，換個方向試試？）")]
        except Exception:
            log.exception("llm chat failed")
            return None, [Beat(None, "（AI 暫時無法回應，請稍後再試）")]
        if not answer.strip():
            return None, [Beat(None, "（AI 沒有產生回覆）")]
        return answer, beats

    def _stream(
        self, system: str, history: list[Message], names: list[str], keep: list[str], emit: Emit | None, turn: Turn
    ) -> tuple[str, list[Beat]]:
        """回傳（完整回覆、尚未送出的段落）。"""
        for attempt in range(STREAM_ATTEMPTS):
            answer, sent = "", 0
            try:
                for piece in traditional_stream(turn.read(self.llm.stream(system, history)), keep):
                    answer += piece
                    # parse_script 會合併同角色的連續段落，所以除了最後一段，其餘都已定稿
                    done = parse_script(answer, names)[:-1]
                    if emit and len(done) > sent:
                        try:
                            emit(done[sent:])
                        except Exception:
                            # 平台送到一半失敗：畫面上可能已有部分段落，不能當成還沒送出就重來
                            log.exception("emit failed after %d beats", sent)
                            raise _Interrupted() from None
                        sent = len(done)
            except (Refused, Cancelled, _Interrupted):
                raise
            except Exception:
                if sent:
                    # 已經送出部分內容，這輪不存檔，提示玩家重來
                    log.exception("stream interrupted after %d beats", sent)
                    raise _Interrupted() from None
                if attempt + 1 == STREAM_ATTEMPTS:
                    raise
                # 上游（尤其免費模型）偶爾一開頭就斷線；還沒送出任何內容，重送玩家不會察覺
                log.warning("stream failed before any beat, retrying", exc_info=True)
                continue
            return answer, parse_script(answer, names)[sent:]
        raise AssertionError("unreachable")

    def _recall(self, story: Story, queries: list[str]) -> tuple[list[str], list[str]]:
        """回傳（相關記憶、相關章節紀錄）；搜尋失敗就當作沒有，不擋對話。"""
        try:
            memories = [self._memory.search(story.chat_id, story.id, q, limit=MEMORY_LIMIT) for q in queries]
            # 章節紀錄在舊對話併入前情提要時才產生，還沒摘要過就不用找
            chapters = [
                self._memory.search_chapters(story.chat_id, story.id, q, limit=CHAPTER_LIMIT) for q in queries if story.summary
            ]
        except Exception:
            log.exception("memory search failed")
            return [], []
        return _merge_ranked(memories, MEMORY_LIMIT), _merge_ranked(chapters, CHAPTER_LIMIT)


def _queries(text: str, recent: Sequence[Message]) -> list[str]:
    """搜尋記憶用的字串：玩家這句話，以及上一段回覆的結尾（「好」「然後呢」這種短句要靠它才找得到相關的事）。

    兩者分開搜：接成一句的話，較長的結尾會蓋過玩家真正提到的人事物。
    """
    last = next((m.text for m in reversed(recent) if m.role == "assistant"), "")
    return [q for q in ("" if text == CONTINUE else text, last[-QUERY_CONTEXT:]) if q.strip()]


def _merge_ranked(results: list[list[str]], limit: int) -> list[str]:
    """依名次輪流取各次搜尋的結果，去掉重複，最多 limit 筆。"""
    ranked = (item for rank in zip_longest(*results) for item in rank if item is not None)
    return list(dict.fromkeys(ranked))[:limit]
