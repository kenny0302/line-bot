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
