"""A→B→A (transition無しの関連記事言及) を主記事Aの1 newsブロックとして扱う。"""

from app.batch.final_validation import article_recurrence_issues
from app.batch.script_structure import merge_related_mention_blocks, normalize_discussion_layout
from app.batch.script_validator import ScriptValidator
from app.programs.profiles import RADIO_TWO_PERSON


def _rows(section, count, article_id=None):
    return [
        {"speaker": "male" if i % 2 == 0 else "female", "section": section,
         "segment": section, "article_id": article_id, "text": "本文です。"}
        for i in range(count)
    ]


def _script(body, discussion_id):
    """body: list of (section, count, article_id)."""
    lines = _rows("intro", 4)
    for section, count, article_id in body:
        lines += _rows(section, count, article_id)
    return lines + _rows("discussion", 7, discussion_id) + _rows("outro", 5)


def _line_count_codes(lines):
    return [f["code"] for f in ScriptValidator(RADIO_TWO_PERSON).validate_structure(lines)
            if f["code"] == "SEGMENT_LINE_COUNT"]


def test_merge_function_cases():
    j = lambda n: [False] + [True] * (n - 1)
    assert merge_related_mention_blocks(["A", "B", "A"], j(3)) == [[0, 1, 2]]
    assert merge_related_mention_blocks(["A", "B"], j(2)) == [[0], [1]]
    assert merge_related_mention_blocks(["A", "B", "C"], j(3)) == [[0], [1], [2]]
    # transition before the returning A -> not joinable
    assert merge_related_mention_blocks(["A", "B", "A"], [False, True, False]) == [[0], [1], [2]]


def test_ep675_pattern_passes_all_checks():
    body = [("news", 5, 1), ("news", 2, 2), ("news", 1, 1)]
    lines = _script(body, discussion_id=1)
    assert _line_count_codes(lines) == []
    assert article_recurrence_issues(lines, []) == []
    repaired, _, issues = normalize_discussion_layout(lines, expected_discussion_article_id=1)
    assert issues == []
    assert repaired == lines


def test_merged_block_over_max_still_fails_line_count():
    lines = _script([("news", 6, 1), ("news", 2, 2), ("news", 1, 1)], discussion_id=1)  # 統合9行 > max 8
    assert _line_count_codes(lines) == ["SEGMENT_LINE_COUNT"]


def test_a_then_b_without_transition_stays_two_blocks():
    lines = _script([("news", 6, 1), ("news", 6, 2)], discussion_id=2)
    assert _line_count_codes(lines) == []
    assert article_recurrence_issues(lines, []) == []
    short = _script([("news", 6, 1), ("news", 2, 2)], discussion_id=2)
    assert _line_count_codes(short) == ["SEGMENT_LINE_COUNT"]


def test_reappearance_across_transition_is_still_reported():
    body = [("news", 6, 1), ("transition", 2, None), ("news", 6, 2),
            ("transition", 2, None), ("news", 6, 1)]
    lines = _script(body, discussion_id=1)
    codes = [f["code"] for f in article_recurrence_issues(lines, [])]
    assert codes == ["ARTICLE_REUSED_IN_NEWS_BLOCKS"]


def test_discussion_target_merged_block_moves_as_one_unit():
    body = [("news", 6, 1), ("news", 2, 2), ("news", 1, 1),
            ("transition", 2, None), ("news", 6, 3)]
    lines = _script(body, discussion_id=1)
    repaired, repairs, issues = normalize_discussion_layout(lines, expected_discussion_article_id=1)
    # first article has no transition to carry -> left for a human, but target is identified
    assert all(i["code"] != "DISCUSSION_ARTICLE_POSITION" for i in issues)

    body = [("transition", 2, None), ("news", 6, 3),
            ("transition", 2, None), ("news", 6, 1), ("news", 2, 2), ("news", 1, 1),
            ("transition", 2, None), ("news", 6, 4)]
    lines = _script(body, discussion_id=1)
    repaired, repairs, issues = normalize_discussion_layout(lines, expected_discussion_article_id=1)
    assert issues == []
    assert [r["code"] for r in repairs] == ["DISCUSSION_REORDERED"]
    news_ids = [l["article_id"] for l in repaired if l["section"] == "news"]
    assert news_ids == [3] * 6 + [4] * 6 + [1] * 6 + [2] * 2 + [1]
