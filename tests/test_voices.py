"""朗讀的聲音：編號、選單，以及替還沒有聲音的角色選一個。"""

import pytest
from media_support import SISTERS, cast, spoken

from line_bot import voices
from line_bot.voices import (
    NARRATOR_VOICE,
    VOICES,
    Voice,
    cast_voices,
    find_voice,
    voice_menu,
)

IDS = [v.id for v in VOICES]


def assign(card, *picks, narrator=NARRATOR_VOICE):
    """回傳（每個角色的聲音, 這次存進故事的）。"""
    kept = {}

    def keep(traits):
        kept.update({name: fields["voice"] for name, fields in traits.items()})
        return card.with_traits(traits)

    return dict(cast_voices(card, picks, narrator, keep)), kept


def test_each_character_keeps_one_voice_of_their_own():
    # 模型替兩個人選了同一個聲音：後面的換成同性別還沒用過的；同一個人選了兩個：以第一句為準
    chosen, kept = assign(SISTERS, ("久遠", 1), ("凜", 1), ("久遠", 3))
    assert chosen == kept == {"久遠": IDS[0], "凜": IDS[1]}
    # 存進故事之後，模型再選別的也不會變
    again, changed = assign(SISTERS.with_traits(spoken(kept)), ("久遠", 3), ("凜", 3))
    assert again == chosen and changed == {}


def test_saved_voice_wins_when_two_readings_chose_at_the_same_time():
    card = SISTERS.with_traits(spoken({"久遠": "first"})).with_traits(spoken({"久遠": "second", "凜": "v"}))
    assert card.voices() == {"久遠": "first", "凜": "v"}


def test_new_speaker_avoids_the_voices_already_taken():
    _, kept = assign(SISTERS.with_traits(spoken({"久遠": IDS[2]})), ("久遠", 1), ("凜", 3))
    assert kept == {"凜": IDS[0]}


@pytest.mark.parametrize("picks", [(0, 99), ("1", None)])
def test_unusable_choice_of_voice_still_gives_everyone_their_own(picks):
    _, kept = assign(SISTERS, *zip(("久遠", "凜"), picks, strict=True))
    assert len({*kept.values()} & {*IDS}) == 2


def test_number_zero_is_no_choice():
    assert assign(SISTERS, ("久遠", 0))[1] == {"久遠": IDS[0]}


def test_voice_is_shared_with_the_same_gender_when_all_are_taken():
    women = {f"女{i}": v.id for i, v in enumerate(VOICES) if v.gender == "女"}
    card = cast(*({"name": n, "description": "x"} for n in [*women, "久遠", "凜"])).with_traits(spoken(women))
    assert assign(card, ("久遠", 2), ("凜", 7))[1] == {"久遠": IDS[1], "凜": IDS[6]}


def test_nobody_is_given_the_narrators_voice():
    # SOUND_VOICE 設成清單裡的聲音時，模型照樣可能選到它
    assert assign(SISTERS, ("久遠", 2), narrator=IDS[1])[1] == {"久遠": IDS[0]}
    # 同性別的都用完了，寧可和別的角色同聲，也不和旁白同聲
    card = SISTERS.with_traits(spoken({"凜": IDS[0], "管家": IDS[2]}))
    assert assign(card, ("久遠", 2), narrator=IDS[1])[1] == {"久遠": IDS[0]}


def test_every_voice_on_the_menu_can_be_chosen_by_its_number(monkeypatch):
    many = tuple(Voice(f"{i:032x}", "女", f"第 {i} 個") for i in range(1, 13))
    monkeypatch.setattr(voices, "VOICES", many)
    menu = voice_menu(SISTERS.with_fields("凜", voice=many[11].id))
    assert "- 凜：12\n" in menu
    for i, voice in enumerate(many, 1):
        assert f"\n{i}. {voice}\n" in menu and find_voice(str(i)) == voice.id


@pytest.mark.parametrize("key", ["0", "8", "01", "１", "-1", "", "x", "A" * 32])
def test_what_is_not_a_voice(key):
    assert find_voice(key) is None
