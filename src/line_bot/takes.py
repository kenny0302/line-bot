"""拍一支影片時已經做好的東西（翻譯、錄音、分鏡、圖、影片片段）。"""

import contextlib
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# 沒有拍完的、已經拍完的都再留這麼久，之後自動刪掉
KEEP_SECONDS = 2 * 24 * 3600


class Takes:
    """用請求的內容認東西：同樣的請求只做一次，請求變了（例如換了聲音或立繪）就重做。

    中途失敗時留著，再拍同一段回覆就只補做剩下的，不會重複付費。
    """

    def __init__(self, root: Path, key: object):
        self._folder = root / _digest(key)
        self._making: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)
        for old in root.glob("*") if root.is_dir() else ():
            if time.time() - old.stat().st_mtime > KEEP_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        if self._closed.is_file():
            # 上一支已經送到聊天室：這次重新拍。舊的先留著，需要時還找得回來
            os.replace(self._folder, self._folder.with_name(f"{self._folder.name}-{uuid.uuid4().hex[:8]}"))

    @property
    def _closed(self) -> Path:
        return self._folder / "closed"

    def _path(self, request: object) -> Path:
        return self._folder / _digest(request)

    def started(self) -> bool:
        return self._folder.is_dir()

    def find(self, request: object) -> bytes | None:
        path = self._path(request)
        return path.read_bytes() if path.is_file() else None

    def get(self, request: object, make: Callable[[], bytes]) -> bytes:
        """做過就拿做好的，沒有才呼叫 make；make 丟例外時什麼都不存。幾個執行緒同時要同一個時只做一次。"""
        path = self._path(request)
        with self._making[path]:
            if not path.is_file():
                self.put(request, make())
            return path.read_bytes()

    def put(self, request: object, data: bytes) -> None:
        path = self._path(request)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 寫到一半中斷時不能留下不完整的檔案
        part = path.with_name(f"{uuid.uuid4().hex}.part")
        part.write_bytes(data)
        os.replace(part, path)

    def value[T](self, request: object, make: Callable[[], T], load: Callable[[Any], T]) -> T:
        """同 get，存的是 dataclass 組成的資料；load 從 JSON 還原。load 丟 ValueError、TypeError 或 KeyError 時重做，
        例如部署了新版，存的格式和現在的程式對不上。"""
        if saved := self.find(request):
            try:
                return load(json.loads(saved))
            except (ValueError, TypeError, KeyError):
                log.warning("saved take no longer fits, making it again", exc_info=True)
                self.forget(request)
        return load(json.loads(self.get(request, lambda: json.dumps(make(), default=asdict).encode())))

    def forget(self, request: object) -> None:
        self._path(request).unlink(missing_ok=True)

    def close(self, request: object, data: bytes) -> None:
        """request 的成品 data 已經送到聊天室：下一次重新拍。現在已經在拍另一支時什麼都不做。"""
        if self.find(request) == data:
            with contextlib.suppress(FileNotFoundError):
                self._closed.touch()


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
