from dataclasses import replace

from app.batch.generate_script import lint_script
from app.batch.script_validator import ScriptValidator
from app.programs.profiles import (
    COMMENTARY_ONE_PERSON,
    COMMENTARY_TWO_PERSON,
    ProgramCastMember,
    ProgramSegment,
    RADIO_TWO_PERSON,
    get_profile_by_id,
)


def test_profile_lint_keeps_legacy_lint_messages_and_adds_unknown_speaker_check():
    validator = ScriptValidator(RADIO_TWO_PERSON)
    lines = [
        {"speaker": "guest", "section": "intro", "text": "導入です。"},
    ]

    structured = validator.validate(lines)
    assert any(issue["code"] == "UNKNOWN_SPEAKER" for issue in structured)
    assert all({"code", "message", "line_indices", "severity"} <= issue.keys() for issue in structured)
    assert any("UNKNOWN_SPEAKER" not in message for message in lint_script(lines, program_profile=RADIO_TWO_PERSON))


def test_validator_detects_segment_order_and_line_count_bounds():
    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("news", "news", 1, 2, 2, ("male",)),
            ProgramSegment("outro", "outro", 2, 1, 1, ("male",)),
        ),
    )
    lines = [
        {"speaker": "male", "section": "news", "segment": "news", "text": "本文です。"},
        {"speaker": "male", "section": "intro", "segment": "intro", "text": "導入です。"},
        {"speaker": "male", "section": "outro", "segment": "outro", "text": "結びです。"},
    ]

    findings = ScriptValidator(profile).validate_structure(lines)
    assert [finding["code"] for finding in findings] == ["SEGMENT_ORDER", "SEGMENT_LINE_COUNT"]
    assert findings[0]["line_indices"] == [0, 1, 2]


def test_validator_detects_segment_line_count_overflow():
    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("news", "news", 1, 1, 1, ("male",)),
            ProgramSegment("outro", "outro", 2, 1, 1, ("male",)),
        ),
    )
    lines = [
        {"speaker": "male", "section": "intro", "segment": "intro", "text": "導入です。"},
        {"speaker": "male", "section": "news", "segment": "news", "text": "説明です。"},
        {"speaker": "male", "section": "news", "segment": "news", "text": "補足です。"},
        {"speaker": "male", "section": "outro", "segment": "outro", "text": "結びです。"},
    ]

    findings = ScriptValidator(profile).validate_structure(lines)
    overflow = next(finding for finding in findings if finding["code"] == "SEGMENT_LINE_COUNT")
    assert "2行" in overflow["message"]
    assert overflow["line_indices"] == [1, 2]


def test_validator_uses_ids_for_repeated_kinds_and_added_section_kinds():
    from app.programs.profiles import validate_program_profile

    profile = replace(
        COMMENTARY_TWO_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("headline_open", "headline", 1, 1, 1, ("male",)),
            ProgramSegment("news", "news", 2, 1, 1, ("male", "female")),
            ProgramSegment("headline_wrap", "headline", 3, 1, 1, ("female",)),
            ProgramSegment("daily_corner", "corner", 4, 1, 1, ("male",)),
            ProgramSegment("outro", "outro", 5, 1, 1, ("female",)),
        ),
    )
    validate_program_profile(profile)
    lines = [
        {"speaker": "male", "section": "intro", "segment": "intro"},
        {"speaker": "male", "section": "headline", "segment": "headline_open"},
        {"speaker": "male", "section": "news", "segment": "news"},
        {"speaker": "female", "section": "headline", "segment": "headline_wrap"},
        {"speaker": "male", "section": "corner", "segment": "daily_corner"},
        {"speaker": "female", "section": "outro", "segment": "outro"},
    ]

    assert ScriptValidator(profile).validate_structure(lines) == []


def test_validator_reports_ambiguous_missing_and_unknown_segment_ids():
    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("headline_open", "headline", 0, 1, 1, ("male",)),
            ProgramSegment("headline_wrap", "headline", 1, 1, 1, ("male",)),
        ),
    )

    findings = ScriptValidator(profile).validate_structure([
        {"speaker": "male", "section": "headline", "segment": "unregistered"},
        {"speaker": "male", "section": "headline"},
    ])

    codes = [finding["code"] for finding in findings]
    assert "UNKNOWN_SEGMENT" in codes
    missing = [finding for finding in findings if finding["code"] == "SEGMENT_MISSING"]
    assert len(missing) == 1
    assert missing[0]["line_indices"] == [1]
    assert all(finding["line_indices"] != [0] for finding in findings if finding["code"] == "SEGMENT_LINE_COUNT")


def test_validator_checks_order_line_counts_and_speakers_per_segment_id():
    profile = replace(
        COMMENTARY_TWO_PERSON,
        segments=(
            ProgramSegment("headline_open", "headline", 0, 1, 1, ("male",)),
            ProgramSegment("headline_wrap", "headline", 1, 2, 2, ("female",)),
        ),
    )
    findings = ScriptValidator(profile).validate_structure([
        {"speaker": "male", "section": "headline", "segment": "headline_wrap"},
        {"speaker": "male", "section": "headline", "segment": "headline_open"},
    ])

    codes = [finding["code"] for finding in findings]
    assert "SEGMENT_SPEAKER" in codes
    assert "SEGMENT_ORDER" in codes
    count_findings = [finding for finding in findings if finding["code"] == "SEGMENT_LINE_COUNT"]
    assert len(count_findings) == 1
    assert count_findings[0]["line_indices"] == [0]
    assert "headline_wrap" in count_findings[0]["message"]


def test_missing_segment_id_is_reported_and_section_fallback_keeps_structure_checks():
    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("news", "news", 1, 2, 2, ("male",)),
            ProgramSegment("outro", "outro", 2, 1, 1, ("male",)),
        ),
    )
    lines = [
        {"speaker": "male", "section": "intro", "segment": "intro", "text": "導入です。"},
        {"speaker": "male", "section": "outro", "segment": "outro", "text": "結びです。"},
        {"speaker": "male", "section": "news", "text": "本文です。"},
    ]

    findings = ScriptValidator(profile).validate_structure(lines)
    codes = [finding["code"] for finding in findings]
    assert "SEGMENT_MISSING" in codes
    assert "SEGMENT_ORDER" in codes
    assert "SEGMENT_LINE_COUNT" in codes
    missing = next(finding for finding in findings if finding["code"] == "SEGMENT_MISSING")
    assert missing["line_indices"] == [2]


def test_one_person_profile_checks_solo_style_and_skips_dialogue_rules():
    validator = ScriptValidator(COMMENTARY_ONE_PERSON)
    lines = [
        {"speaker": "male", "section": "news", "text": "どうしてでしょうか？"},
        {"speaker": "male", "section": "news", "text": "そうですね。"},
    ]

    findings = validator.validate_structure(lines)
    assert [finding["code"] for finding in findings].count("SOLO_DIALOGUE_STYLE") == 2
    assert validator.dialogue_issues(lines) == []


def test_multi_person_profile_runs_dialogue_balance_for_profile_speakers():
    profile = replace(
        COMMENTARY_TWO_PERSON,
        cast=(ProgramCastMember("expert", "佐藤", "解説者"), ProgramCastMember("host", "鈴木", "聞き手")),
        segments=tuple(
            replace(segment, speaker_keys=("expert", "host"))
            for segment in COMMENTARY_TWO_PERSON.segments
        ),
    )
    lines = [
        {"speaker": "host", "section": "news", "text": "なぜでしょうか？"},
        {"speaker": "expert", "section": "news", "text": "理由を説明します。"},
    ]

    messages = ScriptValidator(profile).dialogue_issues(lines)
    assert any("鈴木" in message for message in messages)
    assert any("佐藤" in message for message in messages)


def test_structured_validate_includes_dialogue_and_question_response_findings():
    profile = replace(
        COMMENTARY_TWO_PERSON,
        cast=(ProgramCastMember("expert", "佐藤", "解説者"), ProgramCastMember("host", "鈴木", "聞き手")),
        segments=tuple(
            replace(segment, speaker_keys=("expert", "host"))
            for segment in COMMENTARY_TWO_PERSON.segments
        ),
    )
    lines = [
        {"speaker": "host", "section": "news", "text": "なぜでしょうか？"},
        {"speaker": "expert", "section": "news", "text": "理由を説明します。"},
    ]

    findings = ScriptValidator(profile).validate(lines)
    codes = [finding["code"] for finding in findings]
    assert "HOST_QUESTION_ONLY" in codes
    assert "QA_RELAY" in codes
    severities = {finding["code"]: finding["severity"] for finding in findings}
    assert severities["HOST_QUESTION_ONLY"] == "warning"
    assert severities["QA_RELAY"] == "warning"
    assert all({"code", "message", "line_indices", "severity"} <= finding.keys() for finding in findings)


def test_structured_validate_marks_dialogue_findings_as_warnings_and_missing_answer_as_error():
    validator = ScriptValidator(COMMENTARY_TWO_PERSON)
    lines = [
        {"speaker": "female", "section": "news", "text": "なぜでしょうか？"},
    ]

    findings = validator.validate(lines)
    severities = {finding["code"]: finding["severity"] for finding in findings}
    assert severities["FEMALE_QUESTION_ONLY"] == "warning"
    assert severities["DIRECT_ANSWER_MISSING"] == "error"


def test_reviewed_script_restores_profile_segment_ids_for_structure_validation():
    from app.batch.review_script import _build_revised_script

    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("news", "news", 1, 1, 1, ("male",)),
            ProgramSegment("outro", "outro", 2, 1, 1, ("male",)),
        ),
    )
    source = {
        "program_profile_id": profile.id,
        "date": "2026-09-26",
        "title": "元台本",
        "subtitle": "",
        "style": "solo",
        "mc_gender": "male",
    }
    response = {
        "lines": [
            {"section": "intro", "text": "導入です。"},
            {"section": "news", "text": "記事を説明します。"},
            {"section": "outro", "text": "解説を終わります。"},
        ]
    }

    revised = _build_revised_script(source, response, program_profile=profile)

    assert [line["segment"] for line in revised["lines"]] == ["intro", "news", "outro"]
    findings = ScriptValidator(profile).validate_structure(revised["lines"])
    assert not any(finding["code"].startswith("SEGMENT_") for finding in findings)


def test_reviewed_script_preserves_and_reports_section_missing_from_profile():
    from app.batch.review_script import _build_revised_script

    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 1, ("male",)),
            ProgramSegment("news", "news", 1, 1, 1, ("male",)),
            ProgramSegment("outro", "outro", 2, 1, 1, ("male",)),
        ),
    )
    source = {
        "program_profile_id": profile.id,
        "style": "solo",
        "mc_gender": "male",
    }
    response = {"lines": [{"section": "discussion", "text": "対話形式の行です。"}]}

    revised = _build_revised_script(source, response, program_profile=profile)

    assert revised["lines"][0]["section"] == "discussion"
    assert "segment" not in revised["lines"][0]
    findings = ScriptValidator(profile).validate_structure(revised["lines"])
    unknown = next(finding for finding in findings if finding["code"] == "UNKNOWN_SECTION")
    assert unknown["line_indices"] == [0]


def test_review_postprocessing_preserves_explicit_ids_mismatches_and_ambiguous_rows():
    from app.batch.review_script import _build_revised_script

    profile = replace(
        COMMENTARY_ONE_PERSON,
        segments=(
            ProgramSegment("headline_open", "headline", 0, 1, 1, ("male",)),
            ProgramSegment("headline_wrap", "headline", 1, 1, 1, ("male",)),
            ProgramSegment("daily_corner", "corner", 2, 1, 1, ("male",)),
        ),
    )
    revised = _build_revised_script(
        {"program_profile_id": profile.id},
        {"lines": [
            {"segment": "headline_wrap", "text": "締めの見出しです。"},
            {"section": "headline", "text": "識別できない見出しです。"},
            {"section": "headline", "segment": "daily_corner", "text": "IDと種別が不一致です。"},
        ]},
        program_profile=profile,
    )

    assert revised["lines"][0]["section"] == "headline"
    assert revised["lines"][0]["segment"] == "headline_wrap"
    assert "segment" not in revised["lines"][1]
    assert revised["lines"][2]["section"] == "headline"
    assert revised["lines"][2]["segment"] == "daily_corner"
    findings = ScriptValidator(profile).validate_structure(revised["lines"])
    assert any(finding["code"] == "SEGMENT_MISSING" for finding in findings)
    mismatch = next(finding for finding in findings if finding["code"] == "SEGMENT_SECTION_MISMATCH")
    assert mismatch["line_indices"] == [2]
    from app.batch.final_validation import validate_final_script

    final_result = validate_final_script(
        revised["lines"],
        program_profile=profile,
        commentary=True,
        style="solo",
    )
    assert any(
        finding["code"] == "SEGMENT_SECTION_MISMATCH"
        for finding in final_result["critical_issues"]
    )


def test_legacy_messages_extract_single_list_range_and_joined_line_indexes():
    parse = ScriptValidator.from_legacy_message

    assert parse("[X] transition行 2 と 5 が不正です") ["line_indices"] == [2, 5]
    assert parse("[X] transition行 [1, 2] が不正です") ["line_indices"] == [1, 2]
    assert parse("[X] news行 1〜3 が不正です") ["line_indices"] == [1, 2, 3]


def test_parameterized_registered_profile_resolves_its_configured_speaker():
    profile = get_profile_by_id("commentary_solo", style="solo", mc_gender="female")

    assert profile is not None
    assert profile.speaker_keys == frozenset({"female"})


def test_final_validation_uses_profile_speaker_keys():
    from app.batch.final_validation import validate_final_script

    lines = [
        {"speaker": "guest", "section": "intro", "text": "導入を説明します。"},
        {"speaker": "male", "section": "news", "text": "記事の概要です。"},
        {"speaker": "male", "section": "news", "text": "背景を説明します。"},
        {"speaker": "male", "section": "news", "text": "影響を整理します。"},
        {"speaker": "male", "section": "outro", "text": "解説を終わります。"},
    ]

    result = validate_final_script(lines, commentary=True, style="solo", program_profile=COMMENTARY_ONE_PERSON)
    grammar_issue = next(issue for issue in result["critical_issues"] if issue["code"] == "GRAMMAR_BREAKDOWN")
    assert grammar_issue["line_indices"] == [0]


def _radio_lines(blocks):
    """blocks: list of (section, count); segment id equals section."""
    return [
        {"speaker": "male" if i % 2 == 0 else "female", "section": sec, "segment": sec, "text": "本文です。"}
        for sec, count in blocks for i in range(count)
    ]


def _radio_codes(blocks):
    findings = ScriptValidator(RADIO_TWO_PERSON).validate_structure(_radio_lines(blocks))
    return [f["code"] for f in findings if f["code"] in {"SEGMENT_ORDER", "SEGMENT_LINE_COUNT"}]


def _articles(n, trans=2, news=7):
    return [b for _ in range(n) for b in (("transition", trans), ("news", news))]


def test_radio_multi_article_structure_passes_like_ep665():
    blocks = [("intro", 4), *_articles(3), ("discussion", 7), ("outro", 5)]
    assert _radio_codes(blocks) == []


def test_radio_single_article_and_missing_transition_pass():
    assert _radio_codes([("intro", 4), *_articles(1), ("discussion", 7), ("outro", 5)]) == []
    assert _radio_codes([("intro", 4), ("news", 7), ("discussion", 7), ("outro", 5)]) == []


def test_radio_news_block_bounds_are_per_block():
    for bad in (9, 3):
        blocks = [("intro", 4), *_articles(2), ("transition", 2), ("news", bad),
                  ("discussion", 7), ("outro", 5)]
        assert _radio_codes(blocks) == ["SEGMENT_LINE_COUNT"]
    assert _radio_codes([("intro", 4), *_articles(1, news=8), *_articles(1, news=4),
                         ("discussion", 7), ("outro", 5)]) == []


def test_radio_transition_block_over_two_lines_fails():
    blocks = [("intro", 4), *_articles(1, trans=3), ("discussion", 7), ("outro", 5)]
    assert _radio_codes(blocks) == ["SEGMENT_LINE_COUNT"]


def test_radio_order_violations_fail():
    assert "SEGMENT_ORDER" in _radio_codes(
        [("intro", 4), ("discussion", 7), *_articles(1), ("outro", 5)])
    assert "SEGMENT_ORDER" in _radio_codes(
        [("outro", 5), ("intro", 4), *_articles(1), ("discussion", 7)])


def test_radio_without_news_block_fails():
    codes = _radio_codes([("intro", 4), ("transition", 2), ("discussion", 7), ("outro", 5)])
    assert codes == ["SEGMENT_LINE_COUNT"]
    assert _radio_codes([("intro", 4), ("discussion", 7), ("outro", 5)]) == ["SEGMENT_LINE_COUNT"]


def test_radio_fixed_segments_still_judged_by_total_lines():
    blocks = [("intro", 6), *_articles(1), ("discussion", 7), ("outro", 5)]
    assert _radio_codes(blocks) == ["SEGMENT_LINE_COUNT"]


def _headline_profile():
    return replace(
        RADIO_TWO_PERSON,
        id="radio_headline_custom",
        segments=(
            ProgramSegment("intro", "intro", 0, 1, 5, ("male", "female")),
            ProgramSegment("transition", "transition", 1, 1, 2, ("male", "female")),
            ProgramSegment("headline", "headline", 2, 1, 3, ("male", "female")),
            ProgramSegment("news", "news", 3, 4, 8, ("male", "female")),
            ProgramSegment("discussion", "discussion", 4, 4, 8, ("male", "female")),
            ProgramSegment("outro", "outro", 5, 4, 6, ("male", "female")),
        ),
    )


def _custom_codes(blocks):
    findings = ScriptValidator(_headline_profile()).validate_structure(_radio_lines(blocks))
    return [f["code"] for f in findings if f["code"] == "SEGMENT_ORDER"]


def test_custom_radio_profile_keeps_definition_order_across_repeat_span():
    tail = [("discussion", 4), ("outro", 4)]
    ok = [("intro", 2), ("transition", 1), ("headline", 1), ("news", 4), *tail]
    assert _custom_codes(ok) == []
    two = [("intro", 2), ("transition", 1), ("headline", 1), ("news", 4),
           ("transition", 1), ("headline", 1), ("news", 4), *tail]
    assert _custom_codes(two) == []
    swapped = [("intro", 2), ("transition", 1), ("news", 4), ("headline", 1), *tail]
    assert _custom_codes(swapped) == ["SEGMENT_ORDER"]


def test_consecutive_news_of_different_articles_are_separate_blocks():
    lines = _radio_lines([("intro", 4), ("news", 14), ("discussion", 7), ("outro", 5)])
    for i, line in enumerate(lines):
        if line["section"] == "news":
            line["article_id"] = 1 if i < 4 + 7 else 2
    findings = ScriptValidator(RADIO_TWO_PERSON).validate_structure(lines)
    assert [f["code"] for f in findings] == []


def test_consecutive_transitions_of_different_articles_count_as_one_block():
    lines = _radio_lines([("intro", 4), ("news", 7), ("transition", 3), ("discussion", 7), ("outro", 5)])
    for i, line in enumerate(l for l in lines if l["section"] == "transition"):
        line["article_id"] = i + 10
    findings = ScriptValidator(RADIO_TWO_PERSON).validate_structure(lines)
    assert [f["code"] for f in findings] == ["SEGMENT_LINE_COUNT"]


def test_news_rows_without_article_id_stay_in_current_block():
    lines = _radio_lines([("intro", 4), ("news", 12), ("discussion", 7), ("outro", 5)])
    ids = [1] * 4 + [None] + [2] * 7
    for line, article_id in zip((l for l in lines if l["section"] == "news"), ids):
        line["article_id"] = article_id
    findings = ScriptValidator(RADIO_TWO_PERSON).validate_structure(lines)
    assert [f["code"] for f in findings] == []  # blocks of 5 and 7 lines


def test_article_id_does_not_carry_over_between_news_segments():
    profile = replace(
        RADIO_TWO_PERSON,
        id="radio_two_news",
        segments=(
            ProgramSegment("intro", "intro", 0, 4, 5, ("male", "female")),
            ProgramSegment("news_a", "news", 1, 4, 8, ("male", "female")),
            ProgramSegment("news_b", "news", 2, 4, 8, ("male", "female")),
            ProgramSegment("outro", "outro", 3, 4, 6, ("male", "female")),
        ),
    )
    plan = [("intro", "intro", 4, None), ("news", "news_a", 4, 1),
            ("news", "news_b", 1, None), ("news", "news_b", 7, 2), ("outro", "outro", 5, None)]
    lines = [
        {"speaker": "male", "section": sec, "segment": seg, "article_id": aid, "text": "本文です。"}
        for sec, seg, count, aid in plan for _ in range(count)
    ]
    findings = ScriptValidator(profile).validate_structure(lines)
    assert [f["code"] for f in findings] == []
