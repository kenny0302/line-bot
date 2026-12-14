import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from . import llm
from .bot import Bot
from .config import Settings
from .content import Library
from .memory import NullMemory
from .store import StoryStore
from .story import MEMORY_INSTRUCTIONS

log = logging.getLogger(__name__)


def build_memory(s: Settings, provider=None):
    if not s.memory_enabled:
        return NullMemory()
    from .memory.long_term import Mem0Memory

    if s.llm_provider == "openai_compat":
        # 記憶抽取與主對話走同一家，避免另一家的內容政策擋掉對話紀錄
        llm_config = {"provider": "openai", "config": {
            "model": s.memory_llm_model or s.llm_model, "api_key": s.llm_api_key,
            "openai_base_url": s.llm_base_url, "max_tokens": 2000,
        }}
    else:
        from .llm.claude import DEFAULT_MODEL

        llm_config = {"provider": "anthropic", "config": {"model": s.memory_llm_model or s.llm_model or DEFAULT_MODEL, "max_tokens": 4000}}
        if s.llm_api_key:
            llm_config["config"]["api_key"] = s.llm_api_key

    return Mem0Memory(
        data_dir=s.data_dir,
        llm_config=llm_config,
        embed_model=s.memory_embed_model,
        instructions=MEMORY_INSTRUCTIONS,
        # 記憶抽取是背景的結構化輸出，不需要推理；開著只會變慢、佔掉輸出額度
        no_thinking=s.llm_provider == "openai_compat",
        limiter=getattr(provider, "limiter", None),
    )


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
        )
        bot = Bot(
            llm=provider,
            stories=StoryStore(s.data_dir / "story.db"),
            memory=build_memory(s, provider),
            # 單一 worker：記憶寫入與摘要依序執行
            background=ThreadPoolExecutor(max_workers=1, thread_name_prefix="after-turn"),
            history_turns=s.history_turns,
            library=Library.load(s.content_dir, avatar_dir),
            public_url=s.public_url,
            memory_delay=s.memory_delay,
            avatar_dir=avatar_dir,
        )
        bot.catch_up()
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
        for channel, task in zip(channels, tasks):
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
