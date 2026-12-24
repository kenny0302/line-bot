"""組裝所有 module；FastAPI 提供 GET /avatars 與 /healthz，lifespan 連上已設定 token 的平台。"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from . import llm
from .bot import Bot
from .chronicle import Chronicler
from .config import Settings
from .content import Library
from .llm import Provider
from .media import Studio
from .memory import LongTermMemory, NullMemory
from .openrouter import OpenRouter
from .screenplay import Screenwriter
from .store import StoryStore
from .window import ContextWindow

log = logging.getLogger(__name__)


def build_memory(s: Settings) -> LongTermMemory:
    if not s.memory_enabled:
        return NullMemory()
    from .memory.long_term import Mem0Memory

    return Mem0Memory(s.data_dir)


def build_studio(s: Settings, provider: Provider) -> Studio | None:
    if not (s.image_model or s.sound_model):
        return None
    return Studio(
        s.llm_base_url,
        s.llm_api_key,
        # 寫一小段畫面描述，不需要主對話的思考強度
        provider.for_background(None),
        image_model=s.image_model,
        sound_model=s.sound_model,
        video_model=s.video_model,
        narrator_voice=s.sound_voice,
        portrait_dir=s.data_dir / "portraits",
        stage_dir=s.data_dir / "stages",
        film_dir=s.data_dir / "films",
    )


def build_ears(s: Settings) -> OpenRouter | None:
    if not s.transcribe_model:
        return None
    return OpenRouter(
        s.llm_base_url, s.llm_api_key, image_model=None, sound_model=None, video_model=None, transcribe_model=s.transcribe_model
    )


def build_eyes(s: Settings, provider: Provider) -> Screenwriter | None:
    return Screenwriter(provider.for_pictures(s.vision_model)) if s.vision_model else None


def create_app(settings: Settings | None = None, bot: Bot | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = settings or Settings.from_env()
    avatar_dir = (s.data_dir / "avatars").resolve()
    if bot is None:
        provider = llm.create(
            s.llm_provider,
            s.llm_model,
            s.llm_api_key,
            s.llm_effort,
            base_url=s.llm_base_url,
            max_context=s.llm_max_context,
            thinking=s.llm_thinking,
            max_parallel=s.llm_max_parallel,
            fallback=s.llm_fallback_model,
        )
        stories = StoryStore(s.data_dir / "story.db")
        memory = build_memory(s)
        window = ContextWindow(s.history_turns, provider.input_budget)
        # 記憶抽取與主對話走同一家，避免另一家的內容政策擋掉對話紀錄
        extractor = provider.for_background(s.memory_llm_model) if s.memory_enabled else None
        chronicler = Chronicler(provider, stories, memory, window, extractor, delay=s.memory_delay)
        bot = Bot(
            llm=provider,
            stories=stories,
            memory=memory,
            chronicler=chronicler,
            window=window,
            library=Library.load(s.content_dir, avatar_dir, s.data_dir / "portraits"),
            public_url=s.public_url,
            avatar_dir=avatar_dir,
            portrait_dir=s.data_dir / "portraits",
            studio=build_studio(s, provider),
            video_daily_limit=s.video_daily_limit,
            ears=build_ears(s),
            eyes=build_eyes(s, provider),
        )
        chronicler.catch_up()
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # Discord（gateway）與 Telegram（long polling）都是主動連出去，與 FastAPI 共用同一個 event loop；
        # FastAPI 只負責提供頭像與健康檢查
        channels = []
        if s.discord_token:
            from .discord_channel import DiscordChannel

            channels.append(
                DiscordChannel(
                    bot, s.discord_token, allowed_users=s.discord_allowed_users, allowed_guilds=s.discord_allowed_guilds
                )
            )
        if s.telegram_token:
            from .telegram_channel import TelegramChannel

            channels.append(TelegramChannel(bot, s.telegram_token, allowed_users=s.telegram_allowed_users))
        tasks = [asyncio.create_task(channel.start()) for channel in channels]
        yield
        for channel, task in zip(channels, tasks, strict=True):
            await channel.close()
            task.cancel()

    app = FastAPI(lifespan=lifespan)


    @app.get("/avatars/{name}")
    def avatar(name: str):
        path = (avatar_dir / name).resolve()
        if path.parent != avatar_dir or path.suffix != ".png" or not path.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/healthz")
    def healthz():
        return "ok"

    return app
