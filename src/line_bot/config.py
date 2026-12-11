import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    llm_model: str | None
    llm_api_key: str | None
    llm_effort: str | None
    history_turns: int
    memory_enabled: bool
    memory_llm_model: str | None
    memory_embed_model: str
    data_dir: Path
    content_dir: Path = Path("content")
    public_url: str = ""
    llm_base_url: str | None = None
    llm_max_context: int | None = None
    llm_thinking: bool = False
    llm_max_parallel: int | None = None
    memory_delay: float = 0
    discord_token: str | None = None
    telegram_token: str | None = None
    telegram_allowed_users: frozenset[int] = frozenset()

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            allowed = frozenset(int(v) for v in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",") if v.strip())
        except ValueError:
            raise RuntimeError("TELEGRAM_ALLOWED_USERS 必須是以逗號分隔的 Telegram 使用者 ID（數字，可用 /me 查）") from None
        discord_token = os.getenv("DISCORD_BOT_TOKEN") or None
        telegram_token = os.getenv("TELEGRAM_BOT_TOKEN") or None
        if not discord_token and not telegram_token:
            raise RuntimeError("需要 DISCORD_BOT_TOKEN 或 TELEGRAM_BOT_TOKEN（至少一個）")
        turns = int(os.getenv("CHAT_HISTORY_TURNS", "10"))
        if turns < 1:
            raise RuntimeError("CHAT_HISTORY_TURNS 必須為正整數")
        return cls(
            discord_token=discord_token,
            telegram_token=telegram_token,
            telegram_allowed_users=allowed,
            llm_provider=os.getenv("LLM_PROVIDER", "claude"),
            llm_model=os.getenv("LLM_MODEL") or None,
            llm_api_key=os.getenv("LLM_API_KEY") or None,
            llm_effort=os.getenv("LLM_EFFORT") or None,
            llm_base_url=os.getenv("LLM_BASE_URL") or None,
            llm_max_context=int(v) if (v := os.getenv("LLM_MAX_CONTEXT")) else None,
            llm_thinking=os.getenv("LLM_THINKING", "false").lower() in ("1", "true", "yes"),
            llm_max_parallel=int(v) if (v := os.getenv("LLM_MAX_PARALLEL")) else None,
            memory_delay=float(os.getenv("MEMORY_DELAY_SECONDS", "0")),
            history_turns=turns,
            memory_enabled=os.getenv("MEMORY_ENABLED", "true").lower() not in ("0", "false", "no"),
            memory_llm_model=os.getenv("MEMORY_LLM_MODEL") or None,
            memory_embed_model=os.getenv(
                "MEMORY_EMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
            ),
            data_dir=Path(os.getenv("DATA_DIR", "data")),
            content_dir=Path(os.getenv("CONTENT_DIR", "content")),
            public_url=os.getenv("PUBLIC_URL", "") or (f"https://{d}" if (d := os.getenv("DOMAIN")) else ""),
        )
