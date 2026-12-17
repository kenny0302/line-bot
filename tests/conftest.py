"""測試裡用 time.sleep 或 asyncio.sleep 真的等待超過 1 秒就失敗：多半是替身沒有換到新搬家的 sleep。

在這裡就換掉，之後才載入的 module 用 `_sleep = time.sleep` 取得的也是這一個。
"""

import asyncio
import sys
import time

import pytest

LONGEST = 1.0
_sleep, _async_sleep = time.sleep, asyncio.sleep
_waits: list[str] = []


def _too_long(seconds, frame):
    _waits.append(f"{frame.f_code.co_filename}:{frame.f_lineno} 真的等待 {seconds} 秒")
    pytest.fail(_waits[-1])


def sleep(seconds):
    if seconds > LONGEST:
        _too_long(seconds, sys._getframe(1))
    _sleep(seconds)


async def async_sleep(seconds, result=None):
    """背景迴圈常常一開始等就被取消，所以等滿 1 秒才算。"""
    if seconds <= LONGEST:
        return await _async_sleep(seconds, result)
    frame = sys._getframe(1)
    await _async_sleep(LONGEST)
    _too_long(seconds, frame)


time.sleep, asyncio.sleep = sleep, async_sleep


@pytest.fixture(autouse=True)
def no_real_waiting():
    """在別的執行緒等待時，例外可能沒有人看到：結束時再檢查一次。"""
    _waits.clear()
    yield
    if _waits:
        pytest.fail("\n".join(_waits))
