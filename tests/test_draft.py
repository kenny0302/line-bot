"""讀模型寫的稿：不能用的在這裡就擋下，不會送到收費的服務。"""

import pytest

from line_bot.draft import Draft

MADE = {"place": " a hall. ", "said": "你好。", "empty": " ", "number": 3, "states": ["a.", "b", "", "公主"], "none": None}


def test_text_is_trimmed():
    draft = Draft(MADE)
    assert (draft.english("place"), draft.phrase("place"), draft.raw("said")) == ("a hall.", "a hall", "你好。")
    assert (draft.english("empty", blank=True), draft.optional("missing"), draft.optional("none")) == ("", "", "")
    assert draft.sentences("states", [1, 0]) == ["b", "a."] and draft.phrases("states", [0, 2]) == ["a", ""]


@pytest.mark.parametrize("read", [
    lambda d: d.english("said"),
    lambda d: d.phrase("said"),
    lambda d: d.optional("said"),
    lambda d: d.sentences("states", [3]),
    lambda d: d.phrases("states", [3]),
], ids=["english", "phrase", "optional", "sentences", "phrases"])
def test_only_english_reaches_the_picture_models(read):
    with pytest.raises(ValueError, match="不是英文：(你好|公主)"):
        read(Draft(MADE))


@pytest.mark.parametrize("read", [
    lambda d: d.english("missing"),
    lambda d: d.english("empty"),
    lambda d: d.phrase("empty"),
    lambda d: d.english("number"),
    lambda d: d.optional("number"),
    lambda d: d.raw("none"),
    lambda d: d.sentences("states", [2]),
    lambda d: d.sentences("states", [4]),
    lambda d: d.sentences("place", [0]),
    lambda d: d.drafts("states"),
    lambda d: d.drafts("place"),
    lambda d: Draft(["x"]),
], ids=range(12))
def test_unusable_text_is_refused(read):
    with pytest.raises(ValueError):
        read(Draft(MADE))


def test_only_a_real_true_counts():
    draft = Draft({"yes": True, "text": "false", "one": 1, "list": []})
    assert [draft.flag(k) for k in ("yes", "text", "one", "missing")] == [True, False, False, False]
    assert [draft.given(k) for k in ("yes", "list", "missing")] == [True, False, False]
