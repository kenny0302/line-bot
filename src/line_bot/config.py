"""環境變數。"""

import os
from dataclasses import dataclass
from pathlib import Path

from .llm import DEFAULT_THINKING, THINKING_LEVELS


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
        return frozenset(int(v) for v in os.getenv(name, "").split(",") if v.strip())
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
        discord_token = os.getenv("DISCORD_BOT_TOKEN") or None
        telegram_token = os.getenv("TELEGRAM_BOT_TOKEN") or None
        if not discord_token and not telegram_token:
            raise RuntimeError("需要 DISCORD_BOT_TOKEN 或 TELEGRAM_BOT_TOKEN（至少一個）")
        turns = int(os.getenv("CHAT_HISTORY_TURNS", "10"))
        if turns < 1:
            raise RuntimeError("CHAT_HISTORY_TURNS 必須為正整數")
        image_model, sound_model = os.getenv("IMAGE_MODEL") or None, os.getenv("SOUND_MODEL") or None
        if (image_model or sound_model) and "openrouter.ai" not in os.getenv("LLM_BASE_URL", ""):
            raise RuntimeError("IMAGE_MODEL、SOUND_MODEL 只支援 OpenRouter：LLM_BASE_URL 要是 https://openrouter.ai/api/v1")
        if sound_model and not sound_model.startswith("fish-audio/"):
            raise RuntimeError("SOUND_MODEL 只支援 Fish Audio 的模型（fish-audio/ 開頭）：角色的聲音是它的")
        video_model, video_daily_limit = os.getenv("VIDEO_MODEL") or None, int(os.getenv("VIDEO_DAILY_LIMIT") or 10)
        if video_model and not (image_model and sound_model):
            raise RuntimeError("VIDEO_MODEL 需要 IMAGE_MODEL（畫開頭圖）與 SOUND_MODEL（角色的聲音）")
        if video_daily_limit < 1:
            raise RuntimeError("VIDEO_DAILY_LIMIT 必須為正整數；要關掉影片就把 VIDEO_MODEL 留空")
        return cls(
            llm_fallback_model=os.getenv("LLM_FALLBACK_MODEL") or None,
            video_model=video_model,
            video_daily_limit=video_daily_limit,
            image_model=image_model,
            sound_model=sound_model,
            sound_voice=os.getenv("SOUND_VOICE") or None,
            discord_token=discord_token,
            telegram_token=telegram_token,
            telegram_allowed_users=allowed,
            discord_allowed_users=parse_ids("DISCORD_ALLOWED_USERS", "Discord 使用者 ID，開啟開發者模式後對使用者按右鍵複製"),
            discord_allowed_guilds=parse_ids("DISCORD_ALLOWED_GUILDS", "Discord 伺服器 ID"),
            llm_provider=os.getenv("LLM_PROVIDER", "claude"),
            llm_model=os.getenv("LLM_MODEL") or None,
            llm_api_key=os.getenv("LLM_API_KEY") or None,
            llm_effort=os.getenv("LLM_EFFORT") or None,
            llm_base_url=os.getenv("LLM_BASE_URL") or None,
            llm_max_context=int(v) if (v := os.getenv("LLM_MAX_CONTEXT")) else None,
            llm_thinking=parse_thinking(os.getenv("LLM_THINKING")),
            llm_max_parallel=int(v) if (v := os.getenv("LLM_MAX_PARALLEL")) else None,
            memory_delay=float(os.getenv("MEMORY_DELAY_SECONDS", "0")),
            history_turns=turns,
            memory_enabled=os.getenv("MEMORY_ENABLED", "true").lower() not in ("0", "false", "no"),
            memory_llm_model=os.getenv("MEMORY_LLM_MODEL") or None,
            data_dir=Path(os.getenv("DATA_DIR", "data")),
            content_dir=Path(os.getenv("CONTENT_DIR", "content")),
            public_url=os.getenv("PUBLIC_URL", "") or (f"https://{d}" if (d := os.getenv("DOMAIN")) else ""),
        )
