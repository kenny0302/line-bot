"""媒體測試共用的替身：OpenRouter、寫稿的模型、委託人，以及常用的角色與檔案。檔案放在 conftest 的 media_files。"""

import base64
import io
import json
from pathlib import Path

import httpx
from PIL import Image
from support import CARD

from line_bot.card import Card
from line_bot.llm import Message
from line_bot.media import Studio
from line_bot.turn import Cancelled

BASE = "https://openrouter.ai/api/v1"
MP3 = b"ID3..."

LOOK = "a young woman with long silver hair and a white dress"
SLEEVES = "light-skinned hands, the cuffs of a gray hoodie"
RECENT = [
    Message("assistant", "[旁白] 開場。"),
    Message("user", "kenny：早安"),
    Message("assistant", "[旁白] 夜深了。\n[公主] （轉過身）「哼。」"),
]


def cast(*npcs):
    """玩家的樣子已經決定好的故事。"""
    return Card.from_dict(CARD.to_dict() | {"user_look": SLEEVES, "cast": list(npcs)})


PRINCESS = cast({"name": "公主", "description": "銀色長髮，傲嬌", "look": LOOK})
# 立繪也畫好了：media_files 有這個檔案
OWNED = PRINCESS.with_fields("公主", portrait="p.jpg")
SISTERS = cast(*({"name": n, "description": "x"} for n in ("久遠", "凜", "管家")))


class Files:
    """Studio 存檔案的地方，每個測試自己一份。"""

    root: Path

    def __truediv__(self, name):
        return self.root / name


FILES = Files()


def jpg(size=(300, 400), color="red", kind="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, kind)
    return buf.getvalue()


# 定場圖與立繪要能存成 JPEG，所以服務回傳真的圖
PNG = jpg((640, 360), kind="PNG")


def url(data, kind="jpeg"):
    return {"type": "image_url", "image_url": {"url": f"data:image/{kind};base64,{base64.b64encode(data).decode()}"}}


def drawn(data):
    """繪圖服務的回應。"""
    return {"data": [{"b64_json": base64.b64encode(data).decode(), "media_type": "image/png"}]}


def refused(status):
    return httpx.Response(status, json={"error": {"code": status, "message": "no"}})


JOB = {"id": "j1", "polling_url": f"{BASE}/videos/j1", "status": "pending"}
DONE = JOB | {"status": "completed", "unsigned_urls": [f"{BASE}/videos/j1/content?index=0"]}


class Service:
    """OpenRouter 的替身，requests 記下每個（步驟, 內容）。

    polls 是每次查詢影片進度的回應；responses 換掉某一步的回應：dict 是 JSON，list 依序用、最後一個重複，例外會丟出來。
    """

    def __init__(self, polls=(DONE,), **responses):
        self.polls, self.responses, self.requests = list(polls), responses, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        step = request.url.path.removeprefix("/api/v1/")
        self.requests.append((step, json.loads(request.content) if request.content else None))
        assert request.url.host == "openrouter.ai" and request.headers["authorization"] == "Bearer key"
        match step:
            case "audio/speech":
                default = httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"})
            case "images":
                default = httpx.Response(200, json=drawn(PNG))
            case "videos":
                default = httpx.Response(202, json=JOB)
            case "videos/j1":
                default = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            case "videos/j1/content":
                default = httpx.Response(200, content=b"FILM")
            case _:
                raise AssertionError(step)
        response = self.responses.get(step, default)
        if isinstance(response, list):
            response = response.pop(0) if len(response) > 1 else response[0]
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, json=response) if isinstance(response, dict) else response

    def steps(self):
        return [step for step, _ in self.requests]

    def body(self, step):
        return next(body for s, body in self.requests if s == step)

    def bodies(self, step):
        return [body for s, body in self.requests if s == step]


class Director:
    """寫稿模型的替身：記下提示詞，依序回傳寫好的稿；用完後重複最後一份。"""

    def __init__(self, *scripts):
        self.scripts, self.prompts = list(scripts), []

    def structured(self, system, prompt, schema):
        self.prompts.append(prompt)
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]
        if isinstance(script, Exception):
            raise script
        return script


class Kept:
    """委託人的替身：把決定好的聲音、外觀、立繪補在設定上；claimed 是佔用了幾支影片。"""

    def __init__(self, card, *, cancel_at=None, last=None):
        self.card, self.claimed, self.cancel_at, self.last = card, 0, cancel_at, last

    def keep(self, traits):
        self.card = self.card.with_traits(traits)
        return self.card

    def check(self):
        """第 cancel_at 次要花錢之前，玩家收回了指令。"""
        if self.cancel_at is not None:
            self.cancel_at -= 1
            if self.cancel_at <= 0:
                raise Cancelled()

    def stage(self, *, filmed=False):
        return self.last

    def keep_stage(self, stage):
        self.last = stage

    def claim(self):
        self.claimed += 1

    def release(self):
        self.claimed -= 1


def studio(service=None, writer=None, **kw):
    models = {
        "image_model": "draw",
        "sound_model": "speak",
        "video_model": "film",
        "portrait_dir": FILES.root,
        "stage_dir": FILES / "stages",
        "film_dir": FILES / "films",
    }
    return Studio(BASE, "key", writer or Director(SCENE), transport=httpx.MockTransport(service or Service()), **models | kw)


def directed(*lines):
    """配音稿；lines 是每句的（日文、語氣、聲音編號）。"""
    return {"lines": [{"number": i, "text": t, "tone": tone, "voice": v} for i, (t, tone, v) in enumerate(lines, 1)]}


def looks(*texts):
    return {"looks": [{"number": 9, "look": text} for text in texts]}


def person(character, position="in the center", state="turns away, both hands empty"):
    return {"character": character, "position": position, "state": state}


PLACE = {"place": "a castle hall at night", "camera": "medium shot"}
SCENE = PLACE | {"people": [person(1)]}


def spoken(casting):
    return {name: {"voice": voice} for name, voice in casting.items()}


def new_voices(before, after):
    """這次替角色決定的聲音。"""
    return {name: voice for name, voice in after.voices().items() if name not in before.voices()}
