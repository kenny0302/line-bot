"""結構規則：哪些 StoryStore 方法只能由哪個 module 呼叫。違反時的訊息說明該改用什麼。"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "line_bot"

# 方法名稱 →（唯一允許呼叫的檔案, 其他地方該怎麼做）
OWNED = {
    "update_summary": ("chronicle.py", "進度只在 Chronicler 的佇列上改寫：改呼叫 Chronicler 的公開方法"),
    "update_memorized": ("chronicle.py", "進度只在 Chronicler 的佇列上改寫：改呼叫 Chronicler 的公開方法"),
    "rewind_memorized": ("chronicle.py", "倒回進度用 Chronicler.reply_replaced"),
    "unsummarized": ("chronicle.py", "要前情提要與近期訊息時用 StoryStore.active_with_recent，兩者才會是同一個時間點"),
    "unmemorized": ("chronicle.py", "長期記憶的抽取只在 Chronicler 裡做"),
}


def calls(path: Path):
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            yield node.func.attr, node.lineno


def test_store_methods_are_called_only_by_their_owner():
    violations = [
        f"{path.relative_to(SRC.parent)}:{line} 呼叫 {name}：{OWNED[name][1]}"
        for path in SRC.rglob("*.py")
        if path.name != "store.py"
        for name, line in calls(path)
        if name in OWNED and path.name != OWNED[name][0]
    ]
    assert not violations, "\n".join(violations)
