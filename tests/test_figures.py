"""一幕裡的人：長相固定，衣著跟著劇情變。"""

import pytest

from line_bot.draft import Draft
from line_bot.figures import (
    HANDS_FREE,
    Figure,
    Spot,
    last_outfits,
    player_seen,
    read_outfit,
    read_spots,
    staged,
)

LOOKS = {"久遠": "a tall woman, white shirt", "凜": ""}
COAT = "a red winter coat"


def person(character, position="on the left", **fields):
    return {"character": character, "position": position, **fields}


def read(*people):
    return [spot for _, spot, _ in read_spots(Draft({"people": list(people)}), LOOKS)]


def lines(*spots):
    return list(staged([Figure(s, "smiling") for s in spots]))


def test_usual_clothes_are_drawn_like_the_portrait():
    assert lines(Spot("久遠", LOOKS["久遠"], "on the left"), Spot(None, "an old man", "behind"), Spot("凜", "", "on the right")) == [
        "On the left: the person in reference image 1, a tall woman, white shirt. Keep the face, hair and clothes exactly as in that image. smiling",
        "Behind: an old man. smiling",
        "On the right: the person in reference image 2. Keep the face, hair and clothes exactly as in that image. smiling",
    ]


def test_other_clothes_replace_the_ones_in_the_portrait():
    [line] = lines(Spot("久遠", LOOKS["久遠"], "on the left", COAT))
    assert f"right now this person wears {COAT}." in line
    # 平常的衣著一個字都不能留，不然會和現在穿的打架
    assert "white shirt" not in line and "Keep the face, hair and body exactly as in that image, but not the clothes" in line


def test_speaker_is_recognized_by_what_they_wear_now():
    assert Spot("久遠", LOOKS["久遠"], "x").aside() == " (a tall woman, white shirt)"
    assert Spot("久遠", LOOKS["久遠"], "x", COAT).aside() == f" (wearing {COAT})"
    assert Spot("凜", "", "x").aside() == ""


@pytest.mark.parametrize(("written", "outfit"), [
    (f" {COAT}. ", COAT),
    (f"now wearing {COAT}", COAT),
    (f"dressed in {COAT}", COAT),
    ("", ""), (None, ""), ("None", ""), ("N/A", ""), ("the usual clothes", ""), ("same as usual", ""), ("her usual outfit.", ""),
    ("the usual school uniform", ""), ("same outfit as usual", ""), ("the same clothes as usual", ""), ("as usual", ""), ("wearing her usual clothes", ""),
    ("normal clothes", ""), ("default outfit", ""), ("identical to usual", ""), ("usual clothes, unchanged", ""), ("(none)", ""), ("no change from usual", ""), ("null", ""), ("nothing", ""), ("-", ""),
    ("和平常一樣", ""), ("（都和平常一樣）", ""), ("与平常相同。", ""), ("平常的衣服", ""), ("和「玩家的樣子」一樣", ""), ("無", ""),
    # 開頭像「沒有變」，其實寫了衣服
    ("the usual coat, torn", "the usual coat, torn"), ("same coat as usual but soaked", "same coat as usual but soaked"),
    ("navy blazer", "navy blazer"), ("the usual shirt under a red coat", "the usual shirt under a red coat"),
])
def test_outfit_is_kept_only_when_it_differs(written, outfit):
    assert read_outfit(Draft({"outfit": written}), "outfit") == outfit
    assert read(person(1, outfit=written)) == [Spot("久遠", LOOKS["久遠"], "on the left", outfit)]


@pytest.mark.parametrize("written", [
    "unchanged", "No change.", "no outfit change", "same", "the same outfit", "same as before", "the same clothes as last time", "沒有變化", "沒換", "和上次一樣",
])
def test_unchanged_means_the_clothes_from_last_time(written):
    assert read_outfit(Draft({"outfit": written}), "outfit") == ""
    changed = [Spot("久遠", LOOKS["久遠"], "behind", COAT)]
    people = Draft({"people": [person(1, outfit=written), person(2, "at the door", outfit=written)]})
    assert [spot.outfit for _, spot, _ in read_spots(people, LOOKS, changed)] == [COAT, ""]


def test_outfit_may_be_left_out_but_not_in_chinese():
    assert read_outfit(Draft({}), "outfit") == ""
    with pytest.raises(ValueError, match="英文"):
        read(person(1, outfit="紅色外套"))
    with pytest.raises(ValueError, match="英文"):
        read(person(1, outfit="平常的外套破了"))


def test_people_who_are_not_in_the_cast_have_only_a_look():
    assert read(person(-1, "x"), person(0, "behind.", look="an old man.", outfit=COAT), person(2)) == [
        Spot(None, "an old man", "behind"), Spot("凜", "", "on the left"),
    ]


@pytest.mark.parametrize("people", [[person(3)], [person("1")], [person(1), person(1, "behind")], [person(1, "")], [{"character": 1}], ["x"]])
def test_people_that_cannot_be_staged_are_refused(people):
    with pytest.raises(ValueError):
        read(*people)


def test_player_is_only_hands_and_what_covers_them():
    seen = "The player's hands hold a cup."
    assert player_seen(seen, "pale hands, gray cuffs", "").endswith("cup. Whatever is visible of the player always looks like this: pale hands, gray cuffs.")
    dressed = player_seen(seen, "pale hands, gray cuffs", "black sleeves")
    assert "pale hands, gray cuffs" in dressed and dressed.endswith("right now the player wears black sleeves.")
    assert player_seen(HANDS_FREE, "pale hands", "black sleeves") == HANDS_FREE


def test_only_changed_outfits_are_carried_over():
    spots = [Spot("久遠", "x", "a", COAT), Spot("凜", "", "b"), Spot(None, "an old man", "c")]
    assert last_outfits(spots, "black sleeves") == f"久遠：{COAT}\n玩家：black sleeves"
    assert last_outfits(spots[1:]) == "（都和平常一樣）"
