"""結構規則：哪些方法只能由哪個 module 呼叫。違反時的訊息說明該改用什麼。"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "line_bot"

# 方法名稱 →（唯一允許呼叫的檔案, 其他地方該怎麼做）
OWNED = {
    "update_summary": ("chronicle.py", "進度只在 Chronicler 的佇列上改寫：改呼叫 Chronicler 的公開方法"),
    "update_memorized": ("chronicle.py", "進度只在 Chronicler 的佇列上改寫：改呼叫 Chronicler 的公開方法"),
    "rewind_memorized": ("chronicle.py", "倒回進度用 Chronicler.reply_replaced"),
    "delete_from": ("bot.py", "收回對話用 Bot.undo，它會一併通知 Chronicler 清掉長期記憶"),
    "unsummarized": ("chronicle.py", "要前情提要與近期訊息時用 StoryStore.active_with_recent，兩者才會是同一個時間點"),
    "unmemorized": ("chronicle.py", "長期記憶的抽取只在 Chronicler 裡做"),
}


def calls(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            yield node.func.attr, node.lineno


def test_model_output_is_converted_where_the_names_are_known():
    """Provider 回傳原文，直接拿去用會漏掉簡轉繁。story.py 的函式與 Bot._generate 會帶著名字轉換。

    screenplay.py 的產出是英文與日文，不能轉。
    """

    def scan(node: ast.AST, function: str | None = None):
        if isinstance(node, ast.FunctionDef):
            function = node.name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            bots_own = isinstance(receiver, ast.Name) and receiver.id in ("self", "b")
            if node.func.attr in ("chat", "stream", "structured") and not bots_own:
                yield function, node.func.attr, node.lineno
        for child in ast.iter_child_nodes(node):
            yield from scan(child, function)

    violations = [
        f"{path.relative_to(SRC.parent)}:{line} 直接呼叫模型的 {name}：寫成 story.py 的函式，用 to_traditional 轉換後再回傳"
        for path in SRC.rglob("*.py")
        if path.parent.name != "llm" and path.name not in ("story.py", "screenplay.py")
        for function, name, line in scan(ast.parse(path.read_text(encoding="utf-8"), str(path)))
        if (path.name, function) != ("bot.py", "_generate")
    ]
    assert not violations, "\n".join(violations)


def test_nothing_waits_on_the_threads_that_look_up_dns():
    violations = [
        f"{path.relative_to(SRC.parent)}:{node.lineno} 用了 asyncio 預設的執行緒，佔滿時連 DNS 都查不了：改用 TurnQueue 的執行緒"
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        if node.func.attr == "to_thread"
        or (node.func.attr == "run_in_executor" and isinstance(node.args[0], ast.Constant) and node.args[0].value is None)
    ]
    assert not violations, "\n".join(violations)


def test_store_methods_are_called_only_by_their_owner():
    violations = [
        f"{path.relative_to(SRC.parent)}:{line} 呼叫 {name}：{OWNED[name][1]}"
        for path in SRC.rglob("*.py")
        if path.name != "store.py"
        for name, line in calls(path)
        if name in OWNED and path.name != OWNED[name][0]
    ]
    assert not violations, "\n".join(violations)


def test_only_the_bot_touches_open_turns():
    """哪幾句還能被 /undo 中斷由 Bot 一處決定；其他地方登記或放棄 turn，就會像 62f99a5 之前那樣漏掉。"""
    violations = [
        f"{path.relative_to(SRC.parent)}:{node.lineno} 用了 .turns：改用 Bot.receive 回傳的 Job（用 with 包住，結束時自動放棄）"
        for path in SRC.rglob("*.py")
        if path.name != "bot.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path)))
        if isinstance(node, ast.Attribute) and node.attr == "turns"
    ]
    assert not violations, "\n".join(violations)
