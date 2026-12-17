"""作者撰寫的角色庫與劇本（content/characters/*.yaml、content/scenarios/*.yaml）。"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .avatars import portrait_jpg, square_png
from .card import Card

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class Character:
    id: str
    name: str
    intro: str = ""
    gender: str = ""
    description: str = ""
    examples: list[str] = field(default_factory=list)
    opening: str = ""
    avatar: str = ""  # 處理後的 PNG 檔名（相對於 avatar 目錄），空字串表示沒有頭像
    voice: str = ""  # Fish Audio 的聲音 ID
    look: str = ""  # 固定的英文外觀
    portrait: str = ""  # 處理後的立繪檔名（相對於 portrait 目錄）

    def to_npc(self) -> dict:
        return {
            "name": self.name,
            "intro": self.intro,
            "gender": self.gender,
            "description": self.description,
            "examples": list(self.examples),
            "avatar": self.avatar,
            "voice": self.voice,
            "look": self.look,
            "portrait": self.portrait,
        }


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    intro: str
    cast: list[Character]
    world: str = ""
    user_role: str = ""
    opening: str = ""  # 劇本格式，已標好 [角色名]

    def to_card(self) -> Card:
        return Card(
            title=self.title,
            world=self.world,
            user_role=self.user_role,
            cast=tuple(c.to_npc() for c in self.cast),
            opening_scene=self.opening,
        )


def _text(v) -> str:
    return str(v).strip() if v is not None else ""


def _examples(v) -> list[str]:
    if not v:
        return []
    return [_text(x) for x in v] if isinstance(v, list) else [_text(v)]


def _picture(src: Path, out: Path, convert: Callable[[Path, Path], str]) -> str:
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out.name
    return convert(src, out)


def _yaml_files(d: Path) -> list[Path]:
    # 略過隱藏檔（例如 macOS 打包帶進來的 ._xxx.yaml）
    return sorted(p for p in d.glob("*.y*ml") if not p.name.startswith("."))


def _with_tag(name: str, text: str) -> str:
    """角色卡的開場白是該角色的一段話；沒有標籤就整段標成該角色。"""
    text = text.strip()
    return text if text.startswith(("[", "【")) else f"[{name}] {text}"


class Library:
    def __init__(self, characters: dict[str, Character], scenarios: list[Scenario]):
        self.characters = characters
        self.scenarios = scenarios

    @classmethod
    def load(cls, content_dir: Path, avatar_dir: Path, portrait_dir: Path) -> "Library":
        characters: dict[str, Character] = {}
        for path in _yaml_files(content_dir / "characters"):
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                cid = path.stem
                avatar = portrait = ""
                if raw.get("avatar"):
                    avatar = _picture((path.parent / raw["avatar"]).resolve(), avatar_dir / f"{cid}.png", square_png)
                if raw.get("portrait"):
                    portrait = _picture((path.parent / raw["portrait"]).resolve(), portrait_dir / f"{cid}.jpg", portrait_jpg)
                characters[cid] = Character(
                    id=cid,
                    name=_text(raw["name"]),
                    intro=_text(raw.get("intro")),
                    gender=_text(raw.get("gender")),
                    description=_text(raw.get("description")),
                    examples=_examples(raw.get("examples")),
                    opening=_text(raw.get("opening")),
                    avatar=avatar,
                    voice=_text(raw.get("voice")),
                    look=_text(raw.get("look")),
                    portrait=portrait,
                )
            except Exception:
                log.exception("load character %s failed", path)

        scenarios: list[Scenario] = []
        in_scenario: set[str] = set()
        for path in _yaml_files(content_dir / "scenarios"):
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                cast = [characters[c] for c in raw["cast"]]
                in_scenario.update(raw["cast"])
                scenarios.append(
                    Scenario(
                        id=path.stem,
                        title=_text(raw["title"]),
                        intro=_text(raw.get("intro")),
                        cast=cast,
                        world=_text(raw.get("world")),
                        user_role=_text(raw.get("user_role")),
                        opening=_text(raw.get("opening")) or _with_tag(cast[0].name, cast[0].opening),
                    )
                )
            except KeyError as e:
                log.error("scenario %s 缺少欄位或角色不存在：%s", path, e)
            except Exception:
                log.exception("load scenario %s failed", path)

        # 有開場白的角色自動成為單人劇本
        for c in characters.values():
            if c.opening and not any(s.id == c.id for s in scenarios):
                scenarios.append(Scenario(id=c.id, title=c.name, intro=c.intro, cast=[c], opening=_with_tag(c.name, c.opening)))

        log.info("loaded %d characters, %d scenarios", len(characters), len(scenarios))
        return cls(characters, scenarios)

    def find(self, key: str) -> Scenario | None:
        """以編號（1 起算）或 id 尋找劇本。"""
        if key.isdigit() and 1 <= int(key) <= len(self.scenarios):
            return self.scenarios[int(key) - 1]
        return next((s for s in self.scenarios if s.id == key), None)
