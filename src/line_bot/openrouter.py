"""OpenRouter 的繪圖、語音、影片與語音轉文字服務：組請求、辨認回應、等影片做好。要做什麼、做幾次由 Studio 決定。"""

import base64
import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

# 高畫質的圖可能要一兩分鐘
TIMEOUT = 300
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
# 影片模型一段最多拍幾秒（整數）
LONGEST_CLIP = 15
# 影片做好之前每隔幾秒問一次、最多等多久
POLL_SECONDS = 5
VIDEO_PATIENCE = 600
DOWNLOAD_ATTEMPTS = 3
# 玩家說的是中文
HEARD_LANGUAGE = "zh"
# Fish 的轉寫結果夾著說話人與語氣的標記，例如 <|speaker:0|>、[语气平静]
_MARKS = re.compile(r"<\|[^|>]*\|>|\[[^\[\]]*\]")

# OpenRouter 說明是哪一種額度不夠（limit_source）→ 給玩家看的原因
LIMITS = {
    "openrouter_key_limit": "API key 的使用額度用完了，請管理者到 OpenRouter 調高",
    "openrouter_in_flight_budget": "同時進行的請求太多，暫時超過可用餘額，請過幾分鐘再試",
}

_sleep = time.sleep


class ServiceError(Exception):
    """沒有做出來；訊息是給玩家看的原因。

    retry：服務一時忙不過來，值得馬上再送一次。billed：這次請求可能已經收費。
    """

    def __init__(self, reason: str = "請稍後再試", *, retry: bool = False, billed: bool = False):
        super().__init__(reason)
        self.retry, self.billed = retry, billed


class OrderLost(ServiceError):
    """這張影片訂單不會有結果了，要重新下單。"""


@dataclass(frozen=True)
class Picture:
    data: bytes
    media_type: str

    @property
    def extension(self) -> str:
        return EXTENSIONS[self.media_type]

    @property
    def url(self) -> str:
        """data URL，當成參考圖或影片的開頭圖時用。"""
        return f"data:{self.media_type};base64,{base64.b64encode(self.data).decode()}"


def _image(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


def _trusted(url: str) -> str:
    """查詢進度、下載影片時會帶上 API key，所以只接受 OpenRouter 的網址。"""
    parts = urlparse(url)
    if parts.scheme != "https" or not f".{parts.hostname}".endswith(".openrouter.ai"):
        raise ValueError(f"不是 OpenRouter 的網址：{parts.hostname}")
    return url


def _limit_source(response: httpx.Response) -> str:
    """錯誤回應裡的 limit_source；沒有或格式不對時是空字串。"""
    try:
        return str(response.json()["error"]["metadata"]["limit_source"])
    except (ValueError, KeyError, TypeError):
        return ""


class OpenRouter:
    """每個方法失敗時丟 ServiceError。除了查進度與下載，都不自動重試。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        image_model: str | None,
        sound_model: str | None,
        video_model: str | None,
        transcribe_model: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.image_model, self.sound_model, self.video_model = image_model, sound_model, video_model
        self.transcribe_model = transcribe_model
        self._client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(TIMEOUT, connect=10),
            transport=transport,
        )

    def draw(self, prompt: str, references: Sequence[str] = (), aspect_ratio: str | None = None) -> Picture:
        """references 是參考圖的 data URL，順序就是提示詞裡的 reference image 編號。"""
        body: dict = {"model": self.image_model, "prompt": prompt}
        if references:
            body["input_references"] = [_image(url) for url in references]
        if aspect_ratio:
            body["aspect_ratio"] = aspect_ratio
        response = self._post("images", body)
        try:
            image = response.json()["data"][0]
            media_type = image.get("media_type", "image/png")
            if media_type not in EXTENSIONS:
                raise ValueError(media_type)
            return Picture(base64.b64decode(image["b64_json"]), media_type)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            log.warning("unexpected image response: %.300s", response.text)
            raise ServiceError(billed=True) from None

    def speak(self, turns: list[dict[str, str]]) -> bytes:
        """turns 的每一項是 text、voice 與可省略的 instructions；回傳 mp3。"""
        # Telegram 與 Discord 都能直接播放 mp3；pcm 還要另外轉檔
        response = self._post("audio/speech", {"model": self.sound_model, "input": turns, "response_format": "mp3"})
        if not response.content or not response.headers.get("content-type", "").startswith("audio/"):
            log.warning("unexpected speech response: %.300s", response.text)
            raise ServiceError(retry=True, billed=True)
        return response.content

    def transcribe(self, audio: bytes, audio_format: str) -> str:
        """語音 → 文字，字形照模型給的；沒有聽到說話是空字串。audio_format 例如 ogg、mp3。"""
        body = {
            "model": self.transcribe_model,
            "input_audio": {"data": base64.b64encode(audio).decode(), "format": audio_format},
            "language": HEARD_LANGUAGE,
        }
        response = self._post("audio/transcriptions", body)
        try:
            text = response.json()["text"]
            if not isinstance(text, str):
                raise TypeError(type(text))
        except (ValueError, KeyError, TypeError):
            log.warning("unexpected transcription response: %.300s", response.text)
            raise ServiceError(billed=True) from None
        return " ".join(_MARKS.sub(" ", text).split())

    def order_video(self, prompt: str, frame: str, seconds: int) -> bytes:
        """從開頭圖 frame（data URL）開始拍；回傳訂單，交給 collect_video 等它做好。"""
        body = {
            "model": self.video_model,
            "prompt": prompt,
            "duration": seconds,
            "resolution": "480p",
            "generate_audio": True,
            "frame_images": [_image(frame) | {"frame_type": "first_frame"}],
        }
        return self._post("videos", body).content

    def collect_video(self, order: bytes) -> bytes:
        """等影片做好並下載。丟 OrderLost 以外的錯誤時，同一張訂單之後還可以再來拿，不用再付錢。"""
        try:
            job = self._wait(json.loads(order))
            if job.get("status") != "completed":
                log.warning("video job %s: %s %.300s", job.get("id"), job.get("status"), job.get("error"))
                raise OrderLost()
            return self._download(_trusted(job["unsigned_urls"][0]))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            log.warning("unexpected video response", exc_info=True)
            raise OrderLost() from None

    def _wait(self, job: dict) -> dict:
        url, deadline = _trusted(job["polling_url"]), time.monotonic() + VIDEO_PATIENCE
        while job.get("status", "pending") in ("pending", "in_progress"):
            if time.monotonic() > deadline:
                log.warning("video job %s is still %s", job.get("id"), job.get("status"))
                raise ServiceError("影片做太久了，請稍後再試")
            _sleep(POLL_SECONDS)
            try:
                response = self._client.get(url)
                response.raise_for_status()
                latest = response.json()
                if not (isinstance(latest, dict) and latest.get("status")):
                    raise ValueError(f"沒有進度：{response.text:.200}")
                job = latest
            except (httpx.HTTPError, ValueError) as e:
                # 已經計費了：一次沒問到就再問，不要放棄
                log.warning("poll video failed: %r", e)
        return job

    def _download(self, url: str) -> bytes:
        for left in reversed(range(DOWNLOAD_ATTEMPTS)):
            try:
                response = self._client.get(url, follow_redirects=True)
                response.raise_for_status()
                if response.content:
                    return response.content
                log.warning("downloaded video is empty")
            except httpx.HTTPError as e:
                log.warning("download video failed: %r", e)
            if left:
                _sleep(POLL_SECONDS)
        raise ServiceError()

    def _post(self, path: str, body: dict) -> httpx.Response:
        try:
            response = self._client.post(path, json=body)
        except httpx.HTTPError as e:
            log.warning("%s request failed: %r", path, e)
            # 服務可能已經收到請求並開始做了
            raise ServiceError(billed=True) from None
        if response.is_success:
            return response
        log.warning("%s failed: model=%s %s %.500s", path, body["model"], response.status_code, response.text)
        match response.status_code:
            # 額度的問題也會回 403，要和內容被擋下分開
            case 402 | 403 if (source := _limit_source(response)) in LIMITS:
                raise ServiceError(LIMITS[source])
            case 402:
                raise ServiceError("OpenRouter 的餘額不足")
            case 429:
                raise ServiceError("請求太頻繁，或今天的免費次數用完了", retry=True)
            # 408 是逾時，服務可能已經開始做了
            case code if 400 <= code < 500 and code != 408:
                raise ServiceError("服務不接受這個請求，可能是內容被擋下，或模型設定不對")
            case _:
                raise ServiceError(retry=True, billed=True)
