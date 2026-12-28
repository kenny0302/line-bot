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


def parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def test_model_output_is_converted_where_the_names_are_known():
    """Provider 回傳原文，直接拿去用會漏掉簡轉繁：呼叫模型的函式自己要帶著名字轉換（ReplyWriter 在串流外面轉）。

    看的是「呼叫模型的那個函式（def、async def）裡有沒有呼叫 to_traditional」，不是轉的是不是那一份回覆。
    寫在函式外面的呼叫（module 層、module 層的 lambda）沒有地方轉，一律不行。screenplay.py 的產出是英文與日文，不能轉。
    """
    violations = []
    for path in SRC.rglob("*.py"):
        if path.parent.name == "llm" or path.name == "screenplay.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        parent = parents(tree)
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in ("chat", "stream", "structured")):
                continue
            receiver = call.func.value
            if isinstance(receiver, ast.Name) and receiver.id in ("self", "b"):
                continue
            function = parent.get(call)
            while function and not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                function = parent.get(function)
            where = f"{path.relative_to(SRC.parent)}:{call.lineno}"
            if not function:
                violations.append(f"{where} 在函式外面呼叫模型的 {call.func.attr}：沒有地方用 to_traditional 轉換")
            elif (path.name, function.name) != ("reply.py", "_stream") and not any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in ("to_traditional", "_traditional")
                for c in ast.walk(function)
            ):
                violations.append(f"{where} {function.name} 呼叫模型的 {call.func.attr}，卻沒有用 to_traditional 轉換後再回傳")
    assert not violations, "\n".join(violations)


def test_prompt_blocks_are_put_together_only_by_blocks():
    """提示詞的標籤只寫在 module 層的範本裡，文字用 blocks 的函式填進去。這裡擋的是：

    - 在函式裡寫出帶 </ 的字串（自己接出標籤）
    - 對帶標籤的範本用 .format、.format_map、.replace 或 %，不管範本是這個檔案的、import 進來的，還是 module.NAME
    - 在 blocks.py 以外呼叫 Safe(...)：那等於宣告一段字不用換

    擋不到的：先把範本指派給別的名字再填、把 "<" 和 "/標籤>" 拆開來接。每個欄位另外有行為測試（test_blocks.py）。
    """

    def closes_a_tag(node: ast.AST | None) -> bool:
        return node is not None and any(isinstance(c, ast.Constant) and isinstance(c.value, str) and "</" in c.value for c in ast.walk(node))

    # Telegram 的訊息是 HTML，另外用 html.escape；llm 讀的是模型輸出裡的 <think>
    files = [p for p in SRC.rglob("*.py") if p.name not in ("blocks.py", "telegram_channel.py") and p.parent.name != "llm"]
    trees = {path: ast.parse(path.read_text(encoding="utf-8"), str(path)) for path in files}
    templates = set()
    for tree in trees.values():
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
            if targets and closes_a_tag(node.value):
                templates |= {target.id for target in targets if isinstance(target, ast.Name)}
    assert {"SUMMARY_PROMPT", "NPC_PROMPT", "FILM_PROMPT"} <= templates

    def template(node: ast.AST) -> str | None:
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
        return name if name in templates else None

    violations = set()
    for path, tree in trees.items():
        where = path.relative_to(SRC.parent)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Safe":
                violations.add(f"{where}:{node.lineno} 呼叫了 Safe：只有 blocks.py 能說一段字不用換，改用 block、fill、join")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("format", "format_map", "replace"):
                if name := template(node.func.value):
                    violations.add(f"{where}:{node.lineno} 對 {name} 用 .{node.func.attr}：改用 blocks.fill")
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and (name := template(node.left)):
                violations.add(f"{where}:{node.lineno} 對 {name} 用 %：改用 blocks.fill")
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                continue
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            # docstring 可以舉例
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]
            for inner in (n for statement in body for n in ast.walk(statement)):
                if isinstance(inner, ast.Constant) and isinstance(inner.value, str) and "</" in inner.value:
                    violations.add(f"{where}:{inner.lineno} 在函式裡寫了標籤：改用 blocks.block")
    assert not violations, "\n".join(sorted(violations))


def test_only_the_story_text_reads_the_adult_setting():
    """成人向只影響故事的文字：圖片、影片、語音的 module 不讀這個開關。"""
    readers = {
        path.name
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path)))
        if isinstance(node, ast.Attribute) and node.attr in ("adult", "explicit", "with_adult")
    }
    assert readers <= {"card.py", "content.py", "story.py", "bot.py"}, readers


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
