"""確認測試抓得到錯：對原始碼套用刻意的錯誤（mutant），每個都該讓測試失敗。

用法：uv run python scripts/mutate.py [--timeout 秒] MUTANTS.json [pytest 參數...]
MUTANTS.json 用 - 表示從 stdin 讀，格式：
  {"mutant 名稱": [["src/檔案.py", "原字串", "替換字串"], ...], ...}
每個原字串在檔案裡必須剛好出現一次，替換字串要和它不同；跑任何測試之前先全部檢查。

在暫存副本裡執行，不會動到工作目錄。先跑一次沒改過的測試，沒全過就不判定（結束碼 2）。
結果只有「抓到」算數，其他都讓結束碼為 1：
  存活  測試全過，沒發現這個錯
  逾時  測試卡住而不是失敗；改寫測試，讓它在出錯時會失敗
  無效  測試沒跑起來（例如改出語法錯誤），不能證明什麼
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PASSED, FAILED = 0, 1


def copy_project(to: Path) -> None:
    """複製 git 管理的與還沒加入的檔案；被忽略的（.env、data、.venv）不複製。"""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], capture_output=True, encoding="utf-8", check=True
    )
    for name in filter(None, listed.stdout.split("\0")):
        if Path(name).is_file():
            (to / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(name, to / name)


def problems(root: Path, mutants: dict[str, list[list[str]]]) -> list[str]:
    """寫錯的 mutant：原字串不是剛好一次、或替換後沒有變。同一個 mutant 的多處修改依序套用。"""
    found = []
    for name, edits in mutants.items():
        texts: dict[Path, str] = {}
        for path, old, new in edits:
            p = root / path
            text = texts.setdefault(p, p.read_text(encoding="utf-8") if p.is_file() else "")
            if text.count(old) != 1:
                found.append(f"{name}: {path} 裡的原字串出現 {text.count(old)} 次，應為 1 次")
            elif old == new:
                found.append(f"{name}: {path} 的替換字串和原字串相同")
            else:
                texts[p] = text.replace(old, new)
    return found


def run_tests(root: Path, args: list[str], timeout: float | None) -> tuple[int | None, str]:
    """回傳（pytest 結束碼，逾時是 None；最後一行輸出）。"""
    # PYTHONPATH 排在 .venv 裡指向原始目錄的路徑前面，測到的才是副本
    env = {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *args]
    try:
        r = subprocess.run(cmd, cwd=root, env=env, capture_output=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"超過 {timeout:.0f} 秒"
    lines = (r.stdout.strip() or r.stderr.strip()).splitlines()
    return r.returncode, lines[-1] if lines else ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, help="每個 mutant 的秒數上限，預設是原始測試時間的 4 倍（至少 30 秒）")
    parser.add_argument("mutants")
    options, pytest_args = parser.parse_known_args()
    # 交給 json 的是位元組：一律當 UTF-8 讀，不受系統預設編碼影響（Windows 中文版是 cp950）
    source = sys.stdin.buffer.read() if options.mutants == "-" else Path(options.mutants).read_bytes()
    mutants: dict[str, list[list[str]]] = json.loads(source)
    pytest_args = pytest_args or ["tests"]

    with tempfile.TemporaryDirectory(prefix="mutate-") as tmp:
        root = Path(tmp).resolve()
        copy_project(root)
        if wrong := problems(root, mutants):
            print("\n".join(wrong), file=sys.stderr)
            return 2
        started = time.monotonic()
        code, last = run_tests(root, pytest_args, None)
        if code != PASSED:
            print(f"原始測試還沒全過，無法判定 mutant：{last}", file=sys.stderr)
            return 2
        timeout = options.timeout or max(30, 4 * (time.monotonic() - started))

        ok = True
        for name, edits in mutants.items():
            originals: dict[Path, str] = {}
            for path, old, new in edits:
                p = root / path
                text = p.read_text(encoding="utf-8")
                originals.setdefault(p, text)
                p.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
            code, last = run_tests(root, pytest_args, timeout)
            for p, text in originals.items():
                p.write_text(text, encoding="utf-8", newline="\n")
            verdict = {PASSED: "存活", FAILED: "抓到", None: "逾時"}.get(code, "無效")
            print(f"{verdict}  {name}  ({last})", flush=True)
            ok = ok and verdict == "抓到"
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
