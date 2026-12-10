"""A→B→A (transition無しの関連記事言及) を主記事Aの1 newsブロックとして扱う。"""

import pytest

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
    assert article_recurrence_issues(lines, [], merge_related_mentions=True) == []
    repaired, _, issues = normalize_discussion_layout(lines, expected_discussion_article_id=1)
    assert issues == []
    assert repaired == lines


def test_merged_block_over_max_still_fails_line_count():
    lines = _script([("news", 6, 1), ("news", 2, 2), ("news", 1, 1)], discussion_id=1)  # 統合9行 > max 8
    assert _line_count_codes(lines) == ["SEGMENT_LINE_COUNT"]


def test_a_then_b_without_transition_stays_two_blocks():
    lines = _script([("news", 6, 1), ("news", 6, 2)], discussion_id=2)
    assert _line_count_codes(lines) == []
    assert article_recurrence_issues(lines, [], merge_related_mentions=True) == []
    short = _script([("news", 6, 1), ("news", 2, 2)], discussion_id=2)
    assert _line_count_codes(short) == ["SEGMENT_LINE_COUNT"]


def test_reappearance_across_transition_is_still_reported():
    body = [("news", 6, 1), ("transition", 2, None), ("news", 6, 2),
            ("transition", 2, None), ("news", 6, 1)]
    lines = _script(body, discussion_id=1)
    codes = [f["code"] for f in article_recurrence_issues(lines, [], merge_related_mentions=True)]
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


def test_related_article_reappearing_across_transition_is_still_reported():
    body = [("news", 5, 1), ("news", 2, 2), ("news", 1, 1),
            ("transition", 2, None), ("news", 5, 2)]
    lines = _script(body, discussion_id=1)
    findings = article_recurrence_issues(lines, [], merge_related_mentions=True)
    assert [f["article_ids"] for f in findings] == [[2]]
    assert len(findings[0]["line_indices"]) == 2 + 5


def test_missing_article_id_keeps_blocks_unmerged_everywhere():
    news = _rows("news", 4, 1) + _rows("news", 1, None) + _rows("news", 2, 2) + _rows("news", 1, 1)
    lines = _rows("intro", 4) + news + _rows("discussion", 7, 1) + _rows("outro", 5)
    # same boundary rule in the validator and the recurrence check: no merge
    assert _line_count_codes(lines) == ["SEGMENT_LINE_COUNT", "SEGMENT_LINE_COUNT"]
    assert len(article_recurrence_issues(lines, [], merge_related_mentions=True)) == 1
    _, _, issues = normalize_discussion_layout(lines, expected_discussion_article_id=1)
    assert [i["code"] for i in issues]  # still not safely reorderable


def test_commentary_does_not_merge_recurrence():
    lines = _script([("news", 5, 1), ("news", 2, 2), ("news", 1, 1)], discussion_id=1)
    assert len(article_recurrence_issues(lines, [])) == 1
    assert len(article_recurrence_issues(lines, [], merge_related_mentions=True)) == 0


def _final(lines, **kwargs):
    from unittest.mock import patch

    from app.batch import final_validation

    with patch.object(final_validation, "lint_script", return_value=[]):
        return final_validation.validate_final_script(
            lines, expected_discussion_article_id=1, program_profile=RADIO_TWO_PERSON, **kwargs,
        )


def _outro(lines):
    lines[-4]["text"] = "今日は記事1を振り返りました。"
    lines[-3]["text"] = "みなさんはどう感じましたか？"
    lines[-2]["text"] = "それではまた明日、お会いしましょう。"
    return lines


def test_validate_final_script_within_max_has_no_target_findings():
    lines = _outro(_script([("news", 5, 1), ("news", 2, 2), ("news", 1, 1)], discussion_id=1))
    result = _final(lines)
    codes = {f["code"] for f in result["critical_issues"] + result["warnings"]}
    assert not codes & {"SEGMENT_LINE_COUNT", "ARTICLE_REUSED_IN_NEWS_BLOCKS", "DISCUSSION_ARTICLE_POSITION"}


def test_validate_final_script_ep675_nine_lines_reports_only_over_max():
    lines = _outro(_script([("news", 6, 1), ("news", 2, 2), ("news", 1, 1)], discussion_id=1))
    result = _final(lines)
    issues = result["critical_issues"] + result["warnings"]
    count = [f for f in issues if f["code"] == "SEGMENT_LINE_COUNT"]
    assert len(count) == 1 and count[0]["line_indices"] == list(range(4, 13))
    codes = {f["code"] for f in issues}
    assert not codes & {"ARTICLE_REUSED_IN_NEWS_BLOCKS", "DISCUSSION_ARTICLE_POSITION"}


def test_primary_article_registered_once_in_merged_group():
    lines = _script([("news", 4, 1), ("news", 1, 2), ("news", 1, 1), ("news", 1, 3), ("news", 1, 1)],
                    discussion_id=1)
    assert _line_count_codes(lines) == []
    assert article_recurrence_issues(lines, [], merge_related_mentions=True) == []


def _recurrence_vs_validator(news):
    lines = _rows("intro", 4) + news + _rows("discussion", 7, 1) + _rows("outro", 5)
    merged = article_recurrence_issues(lines, [], merge_related_mentions=True)
    return lines, merged


def test_missing_id_at_tail_or_head_blocks_merge_everywhere():
    tail = _rows("news", 4, 1) + _rows("news", 2, 2) + _rows("news", 1, 1) + _rows("news", 1, None)
    lines, found = _recurrence_vs_validator(tail)
    assert len(found) == 1  # A not merged -> still reported
    assert _line_count_codes(lines) == ["SEGMENT_LINE_COUNT", "SEGMENT_LINE_COUNT"]
    head = _rows("news", 1, None) + _rows("news", 4, 1) + _rows("news", 2, 2) + _rows("news", 1, 1)
    lines, found = _recurrence_vs_validator(head)
    assert len(found) == 1
    assert _line_count_codes(lines) == ["SEGMENT_LINE_COUNT", "SEGMENT_LINE_COUNT"]


def test_missing_id_between_same_article_fragments_is_one_unmerged_block():
    news = (_rows("news", 2, 1) + _rows("news", 1, None) + _rows("news", 1, 1)
            + _rows("news", 2, 2) + _rows("news", 1, 1) + _rows("news", 1, 2))
    lines, found = _recurrence_vs_validator(news)
    # validator blocks: [A,-,A] / [B,B,A,B]. B must not be reported; A is a
    # related mention inside B's block and also its own block, so A is.
    assert [f["article_ids"] for f in found] == [[1]]
    assert _line_count_codes(lines) == []  # 4 + 4 lines


# --- BEE-699: 2〜3行の短い news ブロックは warning ---

def _line_count_findings(lines, profile=RADIO_TWO_PERSON):
    return [f for f in ScriptValidator(profile).validate_structure(lines)
            if f["code"] == "SEGMENT_LINE_COUNT"]


@pytest.mark.parametrize("count", [2, 3])
def test_short_news_block_is_warning(count):
    lines = _script([("news", 6, 1), ("news", count, 2)], discussion_id=2)
    findings = _line_count_findings(lines)
    assert [f["severity"] for f in findings] == ["warning"]


@pytest.mark.parametrize("count", [1, 9])
def test_news_block_outside_warning_range_stays_error(count):
    lines = _script([("news", 6, 1), ("news", count, 2)], discussion_id=2)
    assert [f["severity"] for f in _line_count_findings(lines)] == ["error"]


def test_short_non_news_segment_stays_error():
    lines = _rows("intro", 4) + _rows("news", 6, 1) + _rows("discussion", 7, 1) + _rows("outro", 2)
    findings = _line_count_findings(lines)
    assert [f["severity"] for f in findings] == ["error"]


_EP677_NEWS1 = [
    "新しい認証機能が発表されました。登録端末で本人確認を行う仕組みです。",
    "どんな人が対象になるのですか。",
    "対象は個人利用者で、まず一部地域から始まります。",
    "導入の時期はいつ頃でしょう。",
    "来年春ごろの提供開始が予定されているそうです。",
    "段階的に広がっていく見通しなのですね。",
]
_EP677_NEWS2 = [
    "こちらは、写真コンテストの応募状況です。",
    "応募作品が三百点を超えたそうですよ。",
    "入賞作品は来月、駅前で展示されます。",
]


def _ep677_like_script(last_news_count):
    """短い news ブロック以外は実 lint を通る、ep677 と同じ構成の台本。"""
    def rows(section, texts, article_id=None):
        return [
            {"speaker": "male" if i % 2 == 0 else "female", "section": section,
             "segment": section, "article_id": article_id, "text": text}
            for i, text in enumerate(texts)
        ]

    return (
        rows("intro", [
            "「ニュースのとなり」の時間です。今日も気になるニュースをお届けします。",
            "今日は認証機能と写真コンテストの話題です。",
            "どちらも暮らしに近いニュースですね。",
            "それでは早速いきましょう。",
        ])
        + rows("news", _EP677_NEWS1, 1)
        + rows("transition", ["続いては、地域で開かれた写真コンテストについてです。"], 2)
        + rows("news", _EP677_NEWS2[:last_news_count], 2)
        + rows("transition", ["ここで写真コンテストの話題を少し掘り下げてみましょう。"], 2)
        + rows("discussion", [
            "応募が増えた背景には、スマホで撮影できる手軽さがありそうです。",
            "確かに、高齢の方も気軽に参加できますね。",
            "展示を見に行く人も増えるかもしれません。",
            "地域のにぎわいにつながると嬉しいです。",
            "生活の中の小さな発見が作品になるのですね。",
            "今後の続報に注目したいところです。",
        ], 2)
        + rows("outro", [
            "今日は認証機能と写真コンテストを振り返りました。",
            "みなさんは新しい認証機能をどう感じましたか？",
            "ご意見をお寄せください。",
            "明日もお楽しみに。",
            "それではまた明日、お会いしましょう。",
        ])
    )


def _validate_ep677_like(last_news_count):
    from app.batch import final_validation

    return final_validation.validate_final_script(
        _ep677_like_script(last_news_count),
        expected_discussion_article_id=2,
        program_profile=RADIO_TWO_PERSON,
    )


@pytest.mark.parametrize("count", [2, 3])
def test_ep677_like_short_news_block_synthesizes_with_warning(count):
    # 実際の lint を通し、他に critical が残らないことまで確認する
    result = _validate_ep677_like(count)
    assert result["critical_issues"] == []
    assert result["status"] == "warning"
    assert result["can_synthesize"] is True
    short = [w for w in result["warnings"] if w["code"] == "SEGMENT_LINE_COUNT"]
    assert len(short) == 1
    # 構造側の行番号（短いブロックの位置）が保存される
    assert short[0]["line_indices"] == list(range(11, 11 + count))


def test_ep677_like_one_line_news_block_is_critical():
    result = _validate_ep677_like(1)
    assert result["can_synthesize"] is False
    assert {f["code"] for f in result["critical_issues"]} == {"LINT", "SEGMENT_LINE_COUNT"}
