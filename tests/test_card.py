import time
from dataclasses import replace

import pytest

from line_bot.card import PLAYER, Card, NameTaken, Underage
from line_bot.script import Beat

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


def test_a_name_already_in_the_cast_cannot_join_again():
    with pytest.raises(NameTaken) as taken:
        CARD.with_npc({"name": "宰相", "appearance": "另一個人"})
    assert taken.value.name == "宰相"


def test_adult_cannot_be_turned_on_where_the_setting_names_a_minor():
    grown = CARD.with_adult(True)
    assert grown.adult and grown.explicit() and not CARD.explicit()
    assert not grown.with_adult(False).adult
    young = CARD.with_npc({"name": "學徒", "appearance": "十四歲的少年"})
    with pytest.raises(Underage) as refused:
        young.with_adult(True)
    assert refused.value.where == ["學徒"]
    # 開了之後才加進未成年的角色：開關留著，但不作用；關隨時可以
    joined = grown.with_npc({"name": "學徒", "appearance": "十四歲的少年"})
    assert joined.adult and not joined.explicit() and not joined.with_adult(False).adult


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


def test_adult_setting_is_not_part_of_the_setting_that_gets_rendered():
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
        ("高中女生，年齡：16", True),
        ("年紀約十五", True),
        ("年齡：16", True),
        ("不到18歲", True),
        ("未达十八岁", True),
        ("未满18岁", True),
        ("目前就讀高中", True),
        ("在读初中", True),
        ("愛哭的小女孩", True),
        ("調皮的小男孩", True),
        ("幼童", True),
        ("幼兒", True),
        ("萝莉体型", True),
        ("幼女", True),
        ("女童", True),
        ("正太", True),
        ("高校生", True),
        ("中学生", True),
        ("国中生", True),
        ("高中部的學妹", True),
        ("國中新生", True),
        ("高三班上的風雲人物", True),
        ("初一新生", True),
        ("小六，愛哭", True),
        ("年紀：十五", True),
        ("年齡約 15", True),
        ("14 yrs old", True),
        ("14 Years Old", True),
        ("Teenage girl", True),
        ("aged 15", True),
        ("a child with short hair", True),
        ("looks underage", True),
        ("a schoolgirl uniform", True),
        ("十二岁时失去双亲，现在是佣兵", False),
        ("十二歲起就在酒館打工，如今三十歲", False),
        ("十歲以前住在鄉下，現在是商人", False),
        ("劍術排名全國一、二", False),
        ("小他 3 歲的妻子，今年四十", False),
        ("卅五歲的船長", False),
        ("銀髮\n十八歲", False),
        ("今年升上初二了", True),
        ("16岁的少女", True),
        ("16歳の少女", True),
        ("１６歲", True),
        ("十六七歲的樣子", True),
        ("十三四歲", True),
        ("國中女生", True),
        ("小學女生", True),
        ("高二女生", True),
        ("就讀高二", True),
        ("國三", True),
        ("國一新生", True),
        ("未滿18歲", True),
        ("未滿十八歲", True),
        ("孩童的外表", True),
        ("兒童", True),
        ("幼稚園老師帶的孩子", True),
        ("14 years old", True),
        ("a 16-year-old girl", True),
        ("a teenage girl with silver hair", True),
        ("age: 15", True),
        ("年齡：十八", False),
        ("年齡：28", False),
        ("廿五歲", False),
        ("一百零五歲的長老", False),
        ("大她三歲的學長", False),
        ("小我 2 歲，今年二十六", False),
        ("比玩家高一個頭", False),
        ("身高一米六", False),
        ("全國一流的劍士", False),
        ("大年初一出生", False),
        ("介入別人婚姻的小三", False),
        ("讀高中時認識的朋友，現在三十歲", False),
        ("a 25-year-old woman, childhood friend", False),
        ("118 years old", False),
    ],
)
def test_minors_are_read_from_written_ages_and_school_years(text, minor):
    cards = {
        "標題": replace(CARD, title=text),
        "世界觀": replace(CARD, world=text),
        "玩家身分": replace(CARD, user_role=text),
        "開場": replace(CARD, opening_scene=text),
        "宰相": CARD.with_fields("宰相", appearance=text),
    }
    for where, card in cards.items():
        assert card.minors() == ([where] if minor else []), where
    assert replace(CARD, user_look=text).minors() == (["玩家身分"] if minor else [])


def test_minors_are_read_from_what_a_character_looked_like_before_a_new_portrait():
    redrawn = CARD.with_fields("宰相", appearance="十四歲的少年", new_appearance="銀髮，穿長袍")
    assert redrawn.minors() == ["宰相"]


def test_setting_that_is_not_text_does_not_stop_the_check():
    odd = replace(CARD, world=["王都", {"住民": "十六歲的公主"}], user_role=None)
    assert odd.minors() == ["世界觀"] and replace(odd, world=7).minors() == []
    assert CARD.with_npc({"name": "學徒", "age": 16}).minors() == ["學徒"]


def test_characters_sharing_a_name_or_named_like_a_part_of_the_setting_are_each_read():
    twins = replace(CARD, cast=({"name": "凜", "appearance": "十四歲"}, {"name": "凜", "appearance": "成年女性"}))
    assert twins.minors() == ["凜"]
    assert replace(CARD, cast=({"name": "凜", "appearance": "十四歲"}, {"name": "凜", "appearance": "十五歲"})).minors() == ["凜"]
    assert replace(CARD, opening_scene="十六歲的她", cast=({"name": "開場", "appearance": "成年女性"},)).minors() == ["開場"]


@pytest.mark.parametrize("text", ["年齡" + "\n" * 800 + "x", "age" + " " * 20000 + "x"], ids=["stated", "english"])
def test_long_runs_of_blank_space_do_not_slow_the_check(text):
    started = time.perf_counter()
    assert replace(CARD, world=text).minors() == []
    assert time.perf_counter() - started < 0.5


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
