"""確認測試抓得到錯：對原始碼套用刻意的錯誤（mutant），每個都該讓測試失敗。

用法：uv run python scripts/mutate.py MUTANTS.json [pytest 參數...]
MUTANTS.json 用 - 表示從 stdin 讀，格式：
  {"mutant 名稱": [["src/檔案.py", "原字串", "替換字串"], ...], ...}
每個原字串在檔案裡必須剛好出現一次。存活（測試全過）的 mutant 會讓結束碼為 1。
"""

import json
import subprocess
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    source = sys.stdin.read() if sys.argv[1] == "-" else Path(sys.argv[1]).read_text()
    mutants: dict[str, list[list[str]]] = json.loads(source)
    pytest_args = sys.argv[2:] or ["tests"]
    survived = []
    for name, edits in mutants.items():
        originals: dict[Path, str] = {}
        try:
            for path, old, new in edits:
                p = Path(path)
                originals.setdefault(p, p.read_text())
                text = p.read_text()
                if text.count(old) != 1:
                    raise SystemExit(f"{name}: {path} 裡的原字串出現 {text.count(old)} 次，應為 1 次")
                p.write_text(text.replace(old, new))
            r = subprocess.run(["uv", "run", "pytest", "-q", "-x", *pytest_args], capture_output=True, text=True)
        finally:
            for p, text in originals.items():
                p.write_text(text)
        caught = r.returncode != 0
        last = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr.strip()[-200:]
        print(f"{'抓到' if caught else '存活'}  {name}  ({last})")
        if not caught:
            survived.append(name)
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
