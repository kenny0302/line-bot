"""環境變數。"""

import os
from dataclasses import dataclass
from pathlib import Path

from .llm import DEFAULT_THINKING, THINKING_LEVELS


def _env(name: str) -> str | None:
    """所有設定都用這個讀：留空或只有空白都等於沒有設定。"""
    return (os.getenv(name) or "").strip() or None


def port() -> int:
    return int(_env("PORT") or 8080)


def parse_thinking(value: str | None) -> str:
    """LLM_THINKING：off / low / medium / high；未設定用預設值。舊設定的 true / false 仍可用。"""
    v = (value or "").strip().lower()
    if not v:
        return DEFAULT_THINKING
    if v in ("0", "false", "no"):
        return "off"
    if v in ("1", "true", "yes"):
        return DEFAULT_THINKING
    if v not in THINKING_LEVELS:
        raise RuntimeError(f"LLM_THINKING 必須是 {' / '.join(THINKING_LEVELS)}，收到 {value!r}")
    return v


def parse_ids(name: str, what: str) -> frozenset[int]:
    """以逗號分隔的數字 ID 清單；未設定或空白是空集合。"""
    try:
        return frozenset(int(v) for v in (_env(name) or "").split(",") if v.strip())
    except ValueError:
        raise RuntimeError(f"{name} 必須是以逗號分隔的 {what}（數字）") from None


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    llm_model: str | None
    llm_api_key: str | None
    llm_effort: str | None
    history_turns: int
    memory_enabled: bool
    memory_llm_model: str | None
    data_dir: Path
    content_dir: Path = Path("content")
    public_url: str = ""
    llm_base_url: str | None = None
    llm_max_context: int | None = None
    llm_fallback_model: str | None = None
    llm_thinking: str = DEFAULT_THINKING
    llm_max_parallel: int | None = None
    memory_delay: float = 0
    image_model: str | None = None
    sound_model: str | None = None
    sound_voice: str | None = None
    transcribe_model: str | None = None
    vision_model: str | None = None
    video_model: str | None = None
    video_daily_limit: int = 10
    discord_token: str | None = None
    telegram_token: str | None = None
    telegram_allowed_users: frozenset[int] = frozenset()
    discord_allowed_users: frozenset[int] = frozenset()
    discord_allowed_guilds: frozenset[int] = frozenset()

    @classmethod
    def from_env(cls) -> "Settings":
        allowed = parse_ids("TELEGRAM_ALLOWED_USERS", "Telegram 使用者 ID，可用 /whoami 查")
        discord_token = _env("DISCORD_BOT_TOKEN")
        telegram_token = _env("TELEGRAM_BOT_TOKEN")
        if not discord_token and not telegram_token:
            raise RuntimeError("需要 DISCORD_BOT_TOKEN 或 TELEGRAM_BOT_TOKEN（至少一個）")
        turns = int(_env("CHAT_HISTORY_TURNS") or 10)
        if turns < 1:
            raise RuntimeError("CHAT_HISTORY_TURNS 必須為正整數")
        image_model, sound_model, transcribe_model = _env("IMAGE_MODEL"), _env("SOUND_MODEL"), _env("TRANSCRIBE_MODEL")
        if (image_model or sound_model or transcribe_model) and "openrouter.ai" not in (_env("LLM_BASE_URL") or ""):
            raise RuntimeError(
                "IMAGE_MODEL、SOUND_MODEL、TRANSCRIBE_MODEL 只支援 OpenRouter：LLM_BASE_URL 要是 https://openrouter.ai/api/v1"
            )
        if sound_model and not sound_model.startswith("fish-audio/"):
            raise RuntimeError("SOUND_MODEL 只支援 Fish Audio 的模型（fish-audio/ 開頭）：角色的聲音是它的")
        video_model, video_daily_limit = _env("VIDEO_MODEL"), int(_env("VIDEO_DAILY_LIMIT") or 10)
        if video_model and not (image_model and sound_model):
            raise RuntimeError("VIDEO_MODEL 需要 IMAGE_MODEL（畫開頭圖）與 SOUND_MODEL（角色的聲音）")
        if video_daily_limit < 1:
            raise RuntimeError("VIDEO_DAILY_LIMIT 必須為正整數；要關掉影片就把 VIDEO_MODEL 留空")
        return cls(
            llm_fallback_model=_env("LLM_FALLBACK_MODEL"),
            video_model=video_model,
            video_daily_limit=video_daily_limit,
            image_model=image_model,
            sound_model=sound_model,
            sound_voice=_env("SOUND_VOICE"),
            transcribe_model=transcribe_model,
            vision_model=_env("VISION_MODEL"),
            discord_token=discord_token,
            telegram_token=telegram_token,
            telegram_allowed_users=allowed,
            discord_allowed_users=parse_ids("DISCORD_ALLOWED_USERS", "Discord 使用者 ID，開啟開發者模式後對使用者按右鍵複製"),
            discord_allowed_guilds=parse_ids("DISCORD_ALLOWED_GUILDS", "Discord 伺服器 ID"),
            llm_provider=_env("LLM_PROVIDER") or "claude",
            llm_model=_env("LLM_MODEL"),
            llm_api_key=_env("LLM_API_KEY"),
            llm_effort=_env("LLM_EFFORT"),
            llm_base_url=_env("LLM_BASE_URL"),
            llm_max_context=int(v) if (v := _env("LLM_MAX_CONTEXT")) else None,
            llm_thinking=parse_thinking(_env("LLM_THINKING")),
            llm_max_parallel=int(v) if (v := _env("LLM_MAX_PARALLEL")) else None,
            memory_delay=float(_env("MEMORY_DELAY_SECONDS") or 0),
            history_turns=turns,
            memory_enabled=(_env("MEMORY_ENABLED") or "true").lower() not in ("0", "false", "no"),
            memory_llm_model=_env("MEMORY_LLM_MODEL"),
            data_dir=Path(_env("DATA_DIR") or "data"),
            content_dir=Path(_env("CONTENT_DIR") or "content"),
            public_url=_env("PUBLIC_URL") or (f"https://{d}" if (d := _env("DOMAIN")) else ""),
        )
