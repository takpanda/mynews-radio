"""outro の問い検出（問い＋補足文が1行に混在するケース）のテスト（BEE-695）。"""

from unittest.mock import patch

import pytest

from app.batch.review_script import (
    _contains_question,
    _has_dialogue_outro_contract,
    _is_question,
)

MIXED = "皆さんは今日の話題をどう受け止めましたか。ご意見をお待ちしています。"


@pytest.mark.parametrize(
    "text,expected",
    [
        (MIXED, True),
        ("皆さんは今日の話題をどう受け止めましたか。", True),
        ("皆さんは今日の話題をどう受け止めましたか？", True),
        ("確かなことは分かりません。", False),
        ("今日もありがとうございました。また明日。", False),
        ("先行きは不確か。引き続きお伝えします。", False),
        ("どう思いますか。先行きは不確か。", True),
        ("今日のお相手は、はるか。ご意見をお待ちしています。", False),
        ("", False),
    ],
)
def test_contains_question(text, expected):
    assert _contains_question(text) is expected


def test_is_question_is_unchanged_for_mixed_line():
    # 対話バランス検査で使う _is_question は行末一致のまま
    assert _is_question(MIXED) is False


def _line(text):
    return {"section": "outro", "text": text, "speaker": "female", "article_id": None}


def test_dialogue_outro_contract_accepts_question_with_supplement():
    lines = [_line(MIXED), _line("それではまた明日、お会いしましょう。")]
    assert _has_dialogue_outro_contract(lines) is True


def test_dialogue_outro_contract_rejects_without_question():
    lines = [_line("今日もありがとうございました。"), _line("それではまた明日、お会いしましょう。")]
    assert _has_dialogue_outro_contract(lines) is False


def _codes(outro_texts):
    from app.batch import final_validation

    lines = [
        {"section": "intro", "text": "「ニュースのとなり」の時間です。", "speaker": "male", "article_id": None},
        *[_line(t) for t in outro_texts],
    ]
    with patch.object(final_validation, "lint_script", return_value=[]):
        issues = final_validation._outro_issues(lines, commentary=False)
    return {i["code"] for i in issues}


def test_outro_question_missing_not_raised_for_question_with_supplement():
    assert "OUTRO_QUESTION_MISSING" not in _codes([MIXED, "それではまた明日、お会いしましょう。"])


def test_outro_question_missing_still_raised_without_question():
    codes = _codes(["今日もありがとうございました。", "それではまた明日、お会いしましょう。"])
    assert "OUTRO_QUESTION_MISSING" in codes


def test_declarative_ending_in_ka_is_not_question_in_outro():
    texts = ["先行きは不確か。引き続きお伝えします。", "それではまた明日、お会いしましょう。"]
    assert "OUTRO_QUESTION_MISSING" in _codes(texts)
    assert _has_dialogue_outro_contract([_line(t) for t in texts]) is False


def test_name_ending_in_ka_is_not_question_in_outro():
    texts = ["今日のお相手は、はるか。ご意見をお待ちしています。", "それではまた明日、お会いしましょう。"]
    assert "OUTRO_QUESTION_MISSING" in _codes(texts)
    assert _has_dialogue_outro_contract([_line(t) for t in texts]) is False
