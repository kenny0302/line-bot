from dataclasses import replace

import pytest

from line_bot.card import PLAYER, Card
from line_bot.story import Beat

CARD = Card(
    title="王城陰謀",
    world="中世紀王國",
    user_role="新來的騎士",
    cast=({"name": "公主", "secret": "想逃婚"}, {"name": "宰相", "secret": "政變"}),
    opening_scene="[公主] 「你就是新來的騎士？」",
)


def test_intro_is_the_same_shape_for_every_start():
    assert CARD.intro("開始") == "《王城陰謀》開始\n登場角色：公主、宰相\n你的身分：新來的騎士\n（/cast 查看角色陣容）"
    no_role = Card("t", "", "", ({"name": "久遠"},), "")
    assert no_role.intro("重新開始") == "《t》重新開始\n登場角色：久遠\n（/cast 查看角色陣容）"


def test_cast_edits_return_a_new_card():
    with_bard = CARD.with_npc({"name": "詩人"})
    assert with_bard.names() == ["公主", "宰相", "詩人"] and CARD.names() == ["公主", "宰相"]
    assert CARD.with_fields("宰相", avatar="a.png").avatars() == {"公主": "", "宰相": "a.png"}


def test_opening_beats_and_player_view():
    assert CARD.opening_beats() == [Beat("公主", "「你就是新來的騎士？」")]
    assert "想逃婚" in CARD.render() and "想逃婚" not in CARD.render(full=False)


def test_round_trips_through_its_stored_form():
    assert Card.from_dict(CARD.to_dict()) == CARD


def test_adult_setting_is_stored_and_off_unless_it_is_exactly_true():
    grown = replace(CARD, adult=True)
    assert Card.from_dict(grown.to_dict()) == grown and not CARD.adult
    # 這個欄位出現之前存下的設定沒有它；手寫或模型給的值不是 True 就不算
    old = {k: v for k, v in CARD.to_dict().items() if k != "adult"}
    for stored in ({}, {"adult": "true"}, {"adult": 1}, {"adult": None}):
        assert Card.from_dict(old | stored) == CARD


def test_adult_setting_is_not_part_of_what_pictures_films_and_players_read():
    grown = replace(CARD, adult=True)
    assert grown.render() == CARD.render() and grown.render(full=False) == CARD.render(full=False)


@pytest.mark.parametrize(
    "text, minor",
    [
        ("高中二年級，週末常來借住", True),
        ("嘴硬的高中生", True),
        ("國三學生", True),
        ("今年 16 歲", True),
        ("十七歲的見習騎士", True),
        ("外表像蘿莉的千年龍", True),
        ("還未成年", True),
        ("年齡：五百歲以上，外表是成年女性", False),
        ("28 歲的插畫家", False),
        ("二十五歲", False),
        ("十八歲生日剛過", False),
        ("十二歲時失去雙親，現在是傭兵", False),
        ("比玩家大三歲的學姐", False),
        ("高中時代的同學，現在是上班族", False),
        ("大學研究所學姐，比你高一點", False),
        ("118歲的吸血鬼", False),
        ("大3歲的青梅竹馬", False),
        ("剛滿 18 歲", False),
    ],
    ids=[
        "school-year", "schoolgirl", "junior-high", "digits", "numerals", "childlike", "stated",
        "centuries", "grown-digits", "grown-numerals", "eighteen", "memory", "age-gap", "school-days", "taller", "three-digits",
        "age-gap-digits", "eighteen-digits",
    ],
)
def test_minors_are_read_from_written_ages_and_school_years(text, minor):
    cards = {"世界觀": replace(CARD, world=text), "玩家身分": replace(CARD, user_role=text), "宰相": CARD.with_fields("宰相", appearance=text)}
    for where, card in cards.items():
        assert card.minors() == ([where] if minor else []), where


def test_minors_are_read_from_every_part_of_an_authored_character():
    grown = {"name": "久遠", "intro": "插畫家", "description": "研究所學姐", "examples": ["「嘛……」"]}
    assert Card("t", "", "", (grown,), "").minors() == []
    for part in ({"intro": "嘴硬的高中生"}, {"description": "高中二年級"}, {"examples": ["「我才十六歲！」"]}, {"new_appearance": "看起來約 15 歲"}):
        assert Card("t", "", "", (grown, {**grown, "name": "凜", **part}), "").minors() == ["凜"], part


def test_same_tells_whether_what_a_film_used_is_still_there():
    card = CARD.with_fields("公主", voice="v1", portrait="p.jpg")
    # 沒寫外觀的角色，用到的是空的
    used = {"公主": {"voice": "v1", "portrait": "p.jpg", "look": ""}, PLAYER: {"look": ""}}
    assert card.same(used) and card.same({})
    assert not card.with_fields("公主", voice="v2").same(used)
    assert not card.with_portrait("公主", "new.jpg").same(used)
    assert not card.with_fields(PLAYER, look="gray sleeves").same(used)
    assert not card.same({"路人": {"look": ""}})
    for fields in ({"voice": "v1"}, {"role": "thief"}, {"look": "gray sleeves", "role": "thief"}, {}):
        with pytest.raises(TypeError):
            card.with_fields(PLAYER, **fields)


def test_player_look_stays_once_it_is_decided():
    # 這個欄位出現之前存下的設定沒有它
    assert Card.from_dict({k: v for k, v in CARD.to_dict().items() if k != "user_look"}) == CARD
    worn = CARD.with_traits({PLAYER: {"look": "gray sleeves"}})
    assert worn.user_look == "gray sleeves" and Card.from_dict(worn.to_dict()) == worn and worn.looks() == CARD.looks()
    assert worn.with_traits({PLAYER: {"look": "red sleeves"}}).user_look == "gray sleeves"
    assert worn.with_fields(PLAYER, look="red sleeves").user_look == "red sleeves"
