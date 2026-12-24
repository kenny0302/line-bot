"""環境變數的讀法。"""

import re
from itertools import pairwise
from pathlib import Path

import pytest

from line_bot import main
from line_bot.config import Settings

TEMPLATE = Path(__file__).resolve().parent.parent / "deploy" / "env.template"
NAMES = [*re.findall(r"^([A-Z_]+)=", TEMPLATE.read_text(encoding="utf-8"), re.M), "DATA_DIR", "CONTENT_DIR"]


def served_on(monkeypatch):
    """啟動時用的 port。"""
    used = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda: None)
    monkeypatch.setattr("uvicorn.run", lambda app, port, **kw: used.append(port))
    main()
    return used[0]


@pytest.mark.parametrize("blank", ["", " "])
@pytest.mark.parametrize("name", NAMES)
def test_blank_setting_means_not_set(monkeypatch, name, blank):
    """push-env.sh 請人把不要的設定寫成「名稱=」。"""
    for other in NAMES:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN" if name == "TELEGRAM_BOT_TOKEN" else "TELEGRAM_BOT_TOKEN", "t")
    default = served_on(monkeypatch), Settings.from_env()
    monkeypatch.setenv(name, blank)
    assert (served_on(monkeypatch), Settings.from_env()) == default


def test_port_can_be_set(monkeypatch):
    monkeypatch.setenv("PORT", "9000")
    assert served_on(monkeypatch) == 9000


def test_both_env_templates_describe_the_same_settings():
    root = Path(__file__).resolve().parent.parent

    def settings(name):
        """設定的名字 → 它的說明（上面一行）。"""
        lines = (root / name).read_text(encoding="utf-8").splitlines()
        return {m[1]: above for above, line in pairwise(["", *lines]) if (m := re.match(r"#? ?([A-Z_]+)=", line))}

    local, server = settings(".env.example"), settings("deploy/env.template")
    # 目錄由 docker-compose 決定；網域只有伺服器要
    assert local.keys() - {"CONTENT_DIR", "DATA_DIR"} == server.keys() - {"DOMAIN"}
    assert local["SOUND_VOICE"] == server["SOUND_VOICE"]
