"""
review_script.py — 5-director script review + revision step.

Reads an existing script.json (source_script_path), runs four character-based
LLM reviews, then synthesises all feedback into a revised script written to
output_dir/script.json.  A review.json is also written to output_dir.

Returns a plain dict so the caller never needs to catch an exception from this
module; failures are logged and indicated via the "revised" key.
"""

import json
import logging
import os
import re as _re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from app.batch.generate_script import (
    _is_broken_transition_text,
    _is_generic_transition_reaction_text,
    lint_script,
)
from app.batch.script_contracts import COMMENTARY_IGNORED_LINT_CODES, FAREWELL_RE
from app.batch.script_validator import ScriptValidator
from app.programs.profiles import ProgramProfile, format_cast_personas, get_profile_by_id
from app.programs.prompt_builder import PromptBuilder
from app.prompts.service import load_prompt_template, program_id_for_episode, render_prompt
from app.prompts.solo_sections import require_dialogue_safe, strip_solo_only_sections, unwrap_solo_only_markers
from app.config import get_settings
from app.services.ollama_client import OllamaClient, create_llm_client
from app.services.llm_call_log_service import infer_episode_id, set_llm_context

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Director definitions
# ---------------------------------------------------------------------------

_DIRECTOR_KEYS = ("genius", "beginner", "worried", "positive", "radio")

_PROMPT_FILES: dict[str, str] = {
    "genius":   "review_genius_director.md",
    "beginner": "review_beginner_director.md",
    "worried":  "review_worried_director.md",
    "positive": "review_positive_director.md",
    "radio":    "review_radio_director.md",
}

_PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


def _load_prompt(filename: str) -> str:
    return (_PROMPTS_DIR / filename).read_text(encoding="utf-8")


def _load_review_evidence(
    source_script_path: str,
    summaries_path: str | None = None,
    article: dict | None = None,
) -> list[dict]:
    """Load factual evidence for script review.

    Radio episodes keep ``summaries.json`` next to ``script.json``. Commentary
    episodes instead pass the source article because they have no summaries
    file. If neither is available, the prompt explicitly reports that fact
    verification is unavailable rather than encouraging invented facts.
    """
    candidate_paths: list[Path] = []
    if summaries_path:
        candidate_paths.append(Path(summaries_path))
    candidate_paths.append(Path(source_script_path).with_name("summaries.json"))

    for candidate in candidate_paths:
        try:
            if not candidate.is_file():
                continue
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                evidence = [item for item in payload if isinstance(item, dict)]
                if evidence:
                    return evidence
                continue
            if isinstance(payload, dict) and isinstance(payload.get("summaries"), list):
                evidence = [item for item in payload["summaries"] if isinstance(item, dict)]
                if evidence:
                    return evidence
                continue
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("review_script: failed to load evidence %s: %s", candidate, exc)

    if isinstance(article, dict):
        return [dict(article)]
    return []


def _format_review_evidence(evidence: list[dict]) -> str:
    """Serialize evidence and make an unavailable source explicit."""
    if not evidence:
        return "[]\n（根拠資料は利用できません。要約にない事実を補わず、根拠不足として指摘してください。）"
    return json.dumps(evidence, ensure_ascii=False, indent=2)


def _build_radio_director_style_guidance(style: str) -> str:
    """Return style-specific evaluation guidance for the radio director prompt.

    Args:
        style: Script style — "solo", "dialogue", or empty string (radio script).

    Returns:
        A Japanese-language guidance string that tells the LLM which evaluation
        axes to use and which to skip based on *style*.
    """
    if style == "solo":
        return (
            "## 本台本の形式\n"
            "この台本は **一人喋り（solo）** のコメンタリー形式です。\n"
            "MC は1人であり、対話・掛け合いは存在しません。\n"
            "\n"
            "### 評価の観点（solo モード）\n"
            "- 一人の語り手としてのテンポ・聞きやすさ・飽きさせない工夫\n"
            "- 「聴く」メディアに適した一文の長さ・語彙レベル\n"
            "- 番組の音楽・間合いを考慮した展開\n"
            "- ナレーションとしての自然な流れ（話題の繋ぎ方）\n"
            "\n"
            "### 評価対象外（solo では成立しない観点）\n"
            "- ❌ MC間の対話バランス（一人なので該当しない）\n"
            "- ❌ 男女交互発話（一人なので成立しない）\n"
            "- ❌ transition での前の話題への言及（Contextual Bridge）\n"
            "  これは必須ではありません。一人語りでは「次は〜についてです」\n"
            "  のような単純な繋ぎで十分な場合があります。\n"
            "  （ただし、自然な話題転換ができているかは引き続き評価してよい）\n"
        )
    # dialogue mode (including radio script without style field)
    return (
        "## 本台本の形式\n"
        "この台本は **二人対談（dialogue）** 形式です。\n"
        "MC（male / female）が交互に発話します。\n"
        "\n"
        "### 評価の観点（dialogue モード）\n"
        "- 関連が明示できる記事間では transition が前の話題に自然に言及しているか（Contextual Bridge）\n"
        "  - 関連がある記事間でtransitionで前の話題への言及がなく、単なる告知になっている場合は指摘する\n"
        "  - 関連が薄い記事間の「続いては気象に関する話題です」のような中立的な1行は許容する\n"
        "  - 「そういった極限的な脅威から視点を移して、次に〜」のように関係が伝わる場合は許容する\n"
        "  - 関連があるのに単なる話題告知で終わる場合は指摘する\n"
        "- **記事境界の transition が、必要な場合だけ2行の掛け合いになっているか。**\n"
        "  関連や次の記事の理解補助がない1行は許容し、意味のない相槌だけの2行は1行にするよう指摘すること（discussion直前のtransitionは1行でよい）\n"
        "- MC間の対話バランス（片方だけが情報発信していないか）\n"
        "- discussion が対話形式として成立しているか（男女交互に喋っているか）\n"
        "- **discussion が選んだ1本の記事の内容だけで構成され、他の記事の話題が混ざっていないか**\n"
        "- リスナーが無理なく聴き続けられるテンポ・抑揚・飽きの防止\n"
        "- 「聴く」メディアに適した一文の長さ・語彙レベル\n"
        "- 番組の音楽・間合いを考慮した展開\n"
    )


def _build_output_issue_example(style: str) -> str:
    """Return a style-appropriate output format example for the radio director.

    Args:
        style: Script style — "solo", "dialogue", or empty string (radio script).

    Returns:
        A JSON block string that serves as the output format example in the prompt.
        The example issue is chosen to match the target delivery style so the LLM
        is not biased toward evaluating criteria irrelevant to the style.
    """
    if style == "solo":
        return (
            '{\n'
            '  "character": "ラジオディレクター",\n'
            '  "overall_score": 7,\n'
            '  "issues": [\n'
            '    {\n'
            '      "line_index": 5,\n'
            '      "issue": "一人喋りが単調で同じトーンが続いており、メリハリに欠ける",\n'
            '      "suggestion": "数字を読み上げる箇所で語気を強めたり、意見を述べる前に一拍間を置くなど、強弱をつけると聴きやすい"\n'
            '    }\n'
            '  ],\n'
            '  "general_feedback": "一人喋りとしての聞きやすさについて一言コメント"\n'
            '}'
        )
    return (
        '{\n'
        '  "character": "ラジオディレクター",\n'
        '  "overall_score": 7,\n'
        '  "issues": [\n'
        '    {\n'
        '      "line_index": 3,\n'
        '      "issue": "関連がある記事間のtransitionで前の話題への言及がなく、単なる話題告知になっている",\n'
        '      "suggestion": "前の話題との関係・共通点・対比を入力要約の範囲で一言加える。関連が薄い場合は中立的な1行のままにする"\n'
        '    }\n'
        '  ],\n'
        '  "general_feedback": "音声メディアとしての聴きやすさについて一言コメント"\n'
        '}'
    )


# ---------------------------------------------------------------------------
# Dialogue balance check — 2人目の出演者の質問偏重・一問一答の連続を検知する
#
# generate_radio_script.md / review_synthesize.md の「非質問文の義務化」
# 「一問一答の連続を避ける」要件（BEE-631）が守られているかを news セクション
# 単位で検査する。transition・discussion の構造やプロンプト本文は対象外。
# ---------------------------------------------------------------------------

_QUESTION_SUFFIX_RE = _re.compile(r"(?:[?？]|か)[。!！]?\s*$")


def _apply_review_solo_policy(text: str, mode: str) -> str:
    """solo 台本のレビューだけ solo 専用指示を残し、dialogue・radio では除去する。"""
    if mode == "solo":
        return unwrap_solo_only_markers(text)
    return strip_solo_only_sections(text)


def _is_question(text: str) -> bool:
    """text が疑問文かどうかを判定する。

    末尾が「?」「？」の場合に加えて、「〜ですか。」「〜でしょうか。」のような
    句点付きの疑問終助詞「か」で終わる自然な日本語の疑問文も疑問文として扱う。
    """
    return bool(_QUESTION_SUFFIX_RE.search(text.strip()))


_SENTENCE_SPLIT_RE = _re.compile(r"(?<=[。！？!?])")
# 行途中の文は「不確か。」のように語の一部の「か」を拾わないよう、疑問を示す終止表現に限定する
_EXPLICIT_QUESTION_RE = _re.compile(
    r"(?:[?？]|(?:ます|ました|ません|ませんでした|です|でした|でしょう|だろう)か)[。!！]?\s*$"
)


def _contains_question(text: str) -> bool:
    """text 内に疑問文があれば True を返す。

    outro の「〜ましたか。ご意見をお待ちしています。」のように問いと補足文が
    1行に混在すると、行末一致の `_is_question` では問いを拾えない。
    `_is_question` 自体は対話バランス検査でも使うため変更せず、行全体は従来どおり
    `_is_question` で判定し、加えて各文を疑問を示す終止表現に限って判定する。
    """
    if _is_question(text):
        return True
    return any(
        _EXPLICIT_QUESTION_RE.search(sentence.strip())
        for sentence in _SENTENCE_SPLIT_RE.split(text)
        if sentence.strip()
    )


def _news_blocks(lines: list) -> list:
    """section が連続する "news" 行を記事単位のブロックへまとめて返す。

    transition・discussion など他セクションを挟むとブロックが区切られる。
    各ブロックは (行インデックス, 行dict) のタプルのリスト。
    """
    blocks: list = []
    current: list = []
    for i, line in enumerate(lines):
        if line.get("section") == "news":
            current.append((i, line))
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def check_dialogue_balance(
    lines: list, *, ask_speaker: str = "female", response_speaker: str = "male",
    ask_label: str = "MC2", response_label: str = "MC1",
) -> list[str]:
    """2人目の出演者の発言が質問のみに偏っていないか検査する。

    既存の lint_script（app/batch/generate_script.py）と同じ
    「[TAG] メッセージ」形式でリストを返す。空リストなら合格。

    - [YAMAGUCHI_QUESTION_ONLY]: newsブロック内の2人目の発言が全て疑問文
    - [QA_RELAY]: 2人目の質問に1人目が答えてブロックが終わる
      （質問以外の発言や複数往復を含むブロックは対象外）
    """
    issues: list[str] = []

    for block in _news_blocks(lines):
        female_entries = [
            (i, line.get("text", "")) for i, line in block
            if line.get("speaker") == ask_speaker and line.get("text", "").strip()
        ]
        if not female_entries:
            continue

        if all(_is_question(text) for _, text in female_entries):
            indices = [i for i, _ in female_entries]
            issues.append(
                f"[YAMAGUCHI_QUESTION_ONLY] news行 {indices} の{ask_label}発言が全て疑問文です。"
                "感想・分析・別角度の提起など疑問文以外の発言を1行以上含めてください"
            )

        if len(block) >= 2 and len(female_entries) == 1:
            (prev_idx, prev_line), (last_idx, last_line) = block[-2], block[-1]
            if (
                prev_line.get("speaker") == ask_speaker
                and _is_question(prev_line.get("text", ""))
                and last_line.get("speaker") == response_speaker
            ):
                issues.append(
                    f"[QA_RELAY] news行 {prev_idx}〜{last_idx} が{ask_label}の質問→{response_label}の回答の1往復だけで終わっています。"
                    f"{response_label}の回答の後に{ask_label}の感想・意見などを続けてください"
                )

    return issues


def check_question_response_contract(lines: list) -> list[str]:
    """Check that dialogue questions receive an immediate, non-empty reply.

    Semantic correctness is reviewed by the LLM against the article evidence,
    while this deterministic check catches the structural failures that are
    easy to miss: a question followed by a topic change or by another line from
    the same speaker, and an exact repeated explanation in one article block.
    Solo commentary is intentionally not handled here by the caller.
    """
    issues: list[str] = []
    answerable_sections = {"news", "discussion"}
    seen: dict[tuple[object, str], int] = {}

    for index, line in enumerate(lines):
        section = line.get("section")
        text = str(line.get("text", "") or "").strip()
        if section not in answerable_sections or not text:
            continue

        key = (line.get("article_id"), text)
        if key in seen:
            issues.append(
                f"[EXPLANATION_REPEAT] {section}行 {seen[key]} と {index} が同じ説明を繰り返しています。"
                "質問への回答後は新しい観点を加えてください"
            )
        else:
            seen[key] = index

        if not _is_question(text):
            continue

        next_index = index + 1
        if (
            next_index >= len(lines)
            or lines[next_index].get("section") != section
            or not str(lines[next_index].get("text", "") or "").strip()
            or lines[next_index].get("speaker") == line.get("speaker")
        ):
            issues.append(
                f"[DIRECT_ANSWER_MISSING] {section}行 {index} の質問に直後の相手の回答がありません。"
                "入力要約に根拠がなければ質問を書き換え、推測で回答しないでください"
            )

    return issues


def _has_dialogue_outro_contract(lines: list) -> bool:
    """Return whether outro already has the summary/question and farewell shape."""
    outro = [
        str(line.get("text", "") or "").strip()
        for line in lines
        if line.get("section") == "outro" and str(line.get("text", "") or "").strip()
    ]
    if not outro:
        return False
    return any(_contains_question(text) for text in outro) and bool(FAREWELL_RE.search(outro[-1]))


def _build_contract_preservation_context(
    source: dict, *, program_name: str, style: str,
) -> str:
    """Build explicit correction instructions from the pre-review contract."""
    source_lines = source.get("lines", [])
    if style == "solo":
        return (
            "\n\n## correction/merge 後も維持する品質契約（最優先）\n"
            "- solo の話者・語り口・article_id・section・delivery を維持してください。\n"
            "- 元台本で既に契約を満たしている行は、内容を再生成せず、必要な場合だけその行を"
            "そのまま保持してください。\n"
        )
    intro = next(
        (line for line in source_lines if line.get("section") == "intro"),
        None,
    )
    expected_prefix = f"「{program_name}」の時間です"
    if not intro or not str(intro.get("text", "")).strip().startswith(expected_prefix):
        intro = None
    discussion = [line for line in source_lines if line.get("section") == "discussion"]
    if not discussion or any(
        "[DIRECT_ANSWER_MISSING]" in issue
        for issue in check_question_response_contract(discussion)
    ):
        discussion = []
    outro = [line for line in source_lines if line.get("section") == "outro"]
    if not _has_dialogue_outro_contract(source_lines):
        outro = []
    return (
        "\n\n## correction/merge 後も維持する品質契約（最優先）\n"
        f"- effective_program_name は「{program_name}」です。dialogue の intro 先頭行は、"
        f"必ず「{expected_prefix}」で始めてください。\n"
        "- 元台本で既に契約を満たしている行は、内容を再生成せず、必要な場合だけその行を"
        "そのまま保持してください。\n"
        "- discussion の質問には直後の相手の回答を置き、質問→回答の並びを壊さないでください。\n"
        "- dialogue の outro は振り返りまたは問いを別れの挨拶より前に置き、最終行を別れの挨拶にしてください。\n"
        "- article_id、section、speaker、delivery の意味を保ち、契約行を別セクションへ移動しないでください。\n"
        f"- 元台本の合格済み intro 契約行: {json.dumps(intro, ensure_ascii=False)}\n"
        f"- 元台本の合格済み discussion 契約行: {json.dumps(discussion, ensure_ascii=False)}\n"
        f"- 元台本の合格済み outro 契約行: {json.dumps(outro, ensure_ascii=False)}\n"
        f"- 対象形式: {style or 'dialogue'}\n"
    )


def _question_response_pairs(lines: list[dict]) -> list[tuple[int, int]]:
    """Return question/answer pairs within the same dialogue section."""
    pairs: list[tuple[int, int]] = []
    for index, line in enumerate(lines[:-1]):
        next_line = lines[index + 1]
        if (
            line.get("section") == "discussion"
            and next_line.get("section") == "discussion"
            and str(line.get("text", "") or "").strip()
            and _is_question(str(line.get("text", "") or ""))
            and str(next_line.get("text", "") or "").strip()
            and line.get("speaker") != next_line.get("speaker")
        ):
            pairs.append((index, index + 1))
    return pairs


def _missing_discussion_question_indices(lines: list[dict]) -> list[int]:
    """Return discussion question indexes that lack an immediate answer."""
    missing: list[int] = []
    for index, line in enumerate(lines):
        if line.get("section") != "discussion" or not _is_question(str(line.get("text", "") or "")):
            continue
        next_index = index + 1
        if (
            next_index >= len(lines)
            or lines[next_index].get("section") != "discussion"
            or not str(lines[next_index].get("text", "") or "").strip()
            or lines[next_index].get("speaker") == line.get("speaker")
        ):
            missing.append(index)
    return missing


def _restore_dialogue_contract(
    source_lines: list[dict], revised_lines: list[dict], *, program_name: str,
) -> tuple[list[dict], list[str]]:
    """Restore only pre-approved contract blocks when synthesis breaks them."""
    repaired = [dict(line) for line in revised_lines]
    repairs: list[str] = []
    expected_prefix = f"「{program_name}」の時間です"

    source_intro = next(
        (line for line in source_lines if line.get("section") == "intro"),
        None,
    )
    revised_intro_indices = [
        index for index, line in enumerate(repaired) if line.get("section") == "intro"
    ]
    if (
        source_intro
        and str(source_intro.get("text", "")).strip().startswith(expected_prefix)
        and (
            not revised_intro_indices
            or not str(repaired[revised_intro_indices[0]].get("text", "")).strip().startswith(expected_prefix)
        )
    ):
        if revised_intro_indices:
            repaired[revised_intro_indices[0]] = dict(repaired[revised_intro_indices[0]])
            repaired[revised_intro_indices[0]]["text"] = source_intro.get("text", "")
        else:
            repaired.insert(0, dict(source_intro))
        repairs.append("INTRO_CONTRACT_RESTORED")

    source_discussion = [line for line in source_lines if line.get("section") == "discussion"]
    source_pairs = _question_response_pairs(source_discussion)
    source_discussion_ok = bool(source_discussion) and not any(
        "[DIRECT_ANSWER_MISSING]" in issue
        for issue in check_question_response_contract(source_discussion)
    )
    missing_question_indices = _missing_discussion_question_indices(repaired)
    if source_discussion_ok and source_pairs and missing_question_indices:
        replacement_pairs = [
            source_pairs[min(index, len(source_pairs) - 1)]
            for index in range(len(missing_question_indices))
        ]
        # Insertions can shift later indexes, so repair from the end while
        # preserving each broken question's surrounding reviewed content.
        for target_question_index, (source_question_index, source_answer_index) in reversed(
            list(zip(missing_question_indices, replacement_pairs))
        ):
            repaired[target_question_index] = dict(source_discussion[source_question_index])
            target_answer_index = target_question_index + 1
            if (
                target_answer_index < len(repaired)
                and str(repaired[target_answer_index].get("text", "") or "").strip()
            ):
                # A non-empty line may be a valid reviewed line rather than a
                # broken answer slot. Preserve it and insert the contract answer
                # before it instead of silently deleting reviewed content.
                repaired.insert(
                    target_answer_index, dict(source_discussion[source_answer_index])
                )
            else:
                if target_answer_index < len(repaired):
                    repaired[target_answer_index] = dict(source_discussion[source_answer_index])
                else:
                    repaired.insert(target_answer_index, dict(source_discussion[source_answer_index]))
        repairs.append("DISCUSSION_CONTRACT_RESTORED")

    source_outro = [line for line in source_lines if line.get("section") == "outro"]
    if _has_dialogue_outro_contract(source_lines) and not _has_dialogue_outro_contract(repaired):
        repaired = [line for line in repaired if line.get("section") != "outro"]
        repaired.extend(dict(line) for line in source_outro)
        repairs.append("OUTRO_CONTRACT_RESTORED")

    return repaired, repairs


# ---------------------------------------------------------------------------
# Transition integrity check — 前の記事の締め文と次の記事の告知が1行に
# 混在した壊れたtransition（BEE-661/BEE-662）がレビュー後の最終台本に
# 残っていないかを検査する。
#
# 生成工程（generate_script.py の _ensure_transitions()）は同じ判定条件で
# 壊れたtransitionを検知し、安全なテンプレート文へ置換済みの script.json を
# 本関数の入力とする前提。一方でこのレビュー工程はLLMによる台本再統合
# （review_synthesize.md）を経るため、レビューLLMが新たに複文混在の
# transitionを生成し直す可能性はゼロではない。しかしレビュー工程は次の記事の
# 正しいトピック（記事タイトル・要約）を持たないため、生成工程と同様の
# 安全な置換文を再構成できない。そのため本関数は検知のみを行い review.json
# に記録する（非fatal）。置換が必要な場合は台本を再生成するか、後続の
# レビューサイクルでの修正に委ねる。
# ---------------------------------------------------------------------------

def check_transition_integrity(
    lines: list,
    *,
    program_profile: ProgramProfile | None = None,
) -> list[str]:
    """記事境界のtransition行に、前の記事の締め文と次の記事の告知が混在した
    壊れた文が残っていないかを検査する。

    lint_script（app/batch/generate_script.py）の [TRANSITION_SOLO] と同様に
    連続するtransition行をブロック単位でまとめ、直後がnews行であるブロック
    （＝記事境界のtransition）のみを対象とする。discussion直前のtransitionは
    複文スタイルが正常なため対象外。カスタムprofileではdiscussionの順序・記事
    対応をprofile構造検査に委ねる。
    """
    issues: list[str] = []
    sections = [line.get("section") for line in lines]
    uses_legacy_layout = (
        program_profile is None or PromptBuilder(program_profile).uses_legacy_prompt
    )

    blocks: list[list[int]] = []
    current: list[int] = []
    for i, s in enumerate(sections):
        if s == "transition":
            current.append(i)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    news_indices = [i for i, section in enumerate(sections) if section == "news"]
    discussion_indices = [i for i, section in enumerate(sections) if section == "discussion"]
    if uses_legacy_layout and news_indices and discussion_indices:
        last_news = max(news_indices)
        first_discussion = min(discussion_indices)
        if first_discussion < last_news:
            issues.append(
                "[DISCUSSION_POSITION] discussionが全newsの後にありません"
            )
        discussion_article_ids = {
            lines[i].get("article_id") for i in discussion_indices
        }
        if len(discussion_article_ids) == 1:
            discussion_article_id = next(iter(discussion_article_ids))
            last_news_article_id = lines[last_news].get("article_id")
            if discussion_article_id != last_news_article_id:
                issues.append(
                    "[DISCUSSION_ARTICLE_POSITION] discussion対象記事がニュース部の最後と"
                    f"一致しません（最後のnews article_id={last_news_article_id}, "
                    f"discussion={discussion_article_id}）"
                )

    for block in blocks:
        next_idx = block[-1] + 1
        if next_idx >= len(sections) or sections[next_idx] != "news":
            continue
        if len(block) > 2:
            issues.append(
                f"[TRANSITION_LENGTH] transition行 {block} が{len(block)}行あります"
                "（1行または補助内容を含む2行にしてください）"
            )
        elif len(block) == 2 and lines[block[0]].get("speaker") == lines[block[1]].get("speaker"):
            issues.append(
                f"[TRANSITION_SOLO] transition行 {block} の話者が同一です"
                "（2行構成にする場合はもう一方のMCを使ってください）"
            )
        for i in block:
            text = lines[i].get("text", "")
            if _is_broken_transition_text(text):
                issues.append(
                    f"[TRANSITION_MIXED] transition行 {i} に前の記事の締め文と次の記事の"
                    f"告知が混在している可能性があります: 「{text[:40]}...」"
                )
        if len(block) == 2 and _is_generic_transition_reaction_text(
            lines[block[1]].get("text", "")
        ):
            issues.append(
                f"[TRANSITION_REDUNDANT] transition行 {block[1]} が記事内容を補わない"
                "定型相づちです（関連または理解補助を含めるか、1行にしてください）"
            )

    return issues


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def review_script(
    source_script_path: str,
    output_dir: str,
    *,
    program_name: str = "ニュースのとなり",
    commentary: bool = False,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    summaries_path: str | None = None,
    article: dict | None = None,
    program_profile: ProgramProfile | None = None,
) -> dict:
    """Review *source_script_path* with 5 directors and write a revised script.

    Args:
        source_script_path: Path to the original script.json (read-only).
        output_dir:         Directory for output files (script.json, review.json).
                            The directory must already exist.
        commentary:        Whether this is the commentary generation path.
                           Commentary uses the shared lint exclusions.
        summaries_path:     Optional article summaries JSON path. When omitted,
                            summaries.json next to source_script_path is used.
        article:            Optional source article for commentary scripts.

    Returns:
        dict with keys:
            revised (bool)                    – True when a revised script was written AND
                                                 safe to adopt. 呼び出し元（orchestrate.py /
                                                 radio_pipeline.py / app/api/generate.py）は
                                                 全てこのフラグのみを見て output_dir/script.json
                                                 を本番の script.json へ上書きコピーするため、
                                                 transition_integrity_issues を検出した場合は
                                                 revised が書き出されていても False に強制し、
                                                 呼び出し元に生成工程で既に安全化済みの
                                                 script.json を維持させる（BEE-661/BEE-662,
                                                 CodeReviewer must指摘）。output_dir/script.json
                                                 自体は診断用にそのまま残る。
            review_count (int)                – Number of director reviews that succeeded.
            revision_summary (str)            – LLM-generated summary of changes, or "".
            lines_count (int)                 – Number of lines in the revised script, or 0.
            dialogue_balance_issues (list[str]) – 2人目の質問偏重・一問一答の
                                                   連続を検出した警告。空リストなら合格。
                                                   (style="solo" の台本では常に空)
            question_response_issues (list[str]) – 質問直後の回答欠落と同じ説明の
                                                   反復を検出した警告。空リストなら合格。
            transition_integrity_issues (list[str]) – 記事境界のtransitionに前の記事の
                                                   締め文と次の記事の告知が混在した壊れた
                                                   文（BEE-661/BEE-662）を検出した警告。
                                                   空リストなら合格。検知した場合、次の記事の
                                                   正しいトピックを持たないため自動置換は
                                                   行わず、代わりに revised を False に落とす
                                                   ことでレビュー版の採用自体を止める
                                                   （生成工程の _ensure_transitions() が同じ
                                                   判定条件で検知・置換済みの安全な
                                                   script.json が既に存在する前提）。
    """
    settings = get_settings()

    # --- Load original script ---
    try:
        source: dict = json.loads(Path(source_script_path).read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("review_script: failed to read source script %s: %s", source_script_path, exc)
        return {
            "revised": False,
            "review_count": 0,
            "revision_summary": "",
            "lines_count": 0,
            "dialogue_balance_issues": [],
            "question_response_issues": [],
            "transition_integrity_issues": [],
            "post_review_lint_issues": [],
            "contract_repairs": [],
        }

    script_json_str = json.dumps(source, ensure_ascii=False, indent=2)
    review_dir = Path(output_dir)
    review_dir.mkdir(parents=True, exist_ok=True)
    try:
        (review_dir / "original_script.json").write_text(
            script_json_str + "\n", encoding="utf-8"
        )
    except OSError:
        logger.warning("review_script: failed to persist original script", exc_info=True)
    review_evidence = _load_review_evidence(source_script_path, summaries_path, article)
    article_summaries_json = _format_review_evidence(review_evidence)
    profile = program_profile or get_profile_by_id(
        str(source.get("program_profile_id", "")),
        style=str(source.get("style", "solo")),
        mc_gender=str(source.get("mc_gender", "male")),
    )
    persona_profile = profile
    if persona_profile is None:
        if commentary:
            persona_profile = get_profile_by_id(
                "commentary_solo" if source.get("style", "solo") == "solo" else "commentary_dialogue",
                style=str(source.get("style", "solo")),
                mc_gender=str(source.get("mc_gender", "male")),
            )
        else:
            persona_profile = get_profile_by_id("radio_news_neighbor")
    validator = ScriptValidator(profile) if profile is not None else None

    reviews: dict[str, dict] = {}
    review_count = 0
    revised = False
    revision_summary = ""
    lines_count = 0
    revised_script: dict | None = None
    contract_repairs: list[str] = []

    client_factory = (lambda: create_llm_client(llm_provider, llm_model)) if (llm_provider or llm_model) else (lambda: OllamaClient(settings.ollama_base_url, settings.ollama_model))
    episode_id = infer_episode_id(source_script_path)
    program_id = program_id_for_episode(episode_id) or source.get("program_profile_id")
    with client_factory() as client:

        # --- Step 1: collect individual director reviews ---
        style = source.get("style", "")

        for key in _DIRECTOR_KEYS:
            try:
                if key == "radio":
                    style_guidance = _build_radio_director_style_guidance(style)
                    output_issue_example = _build_output_issue_example(style)
                    rendered = render_prompt(
                        "review_radio_director",
                        {
                            "script_json": script_json_str,
                            "style_guidance": style_guidance,
                            "output_issue_example": output_issue_example,
                            "article_summaries_json": article_summaries_json,
                        },
                        program_id=program_id,
                    )
                else:
                    rendered = render_prompt(
                        f"review_{key}_director",
                        {
                            "script_json": script_json_str,
                            "article_summaries_json": article_summaries_json,
                        },
                        program_id=program_id,
                    )
                set_llm_context(
                    client,
                    phase="review",
                    episode_id=episode_id,
                    prompt_version_id=rendered.version_id,
                )
                result = client.generate_json(rendered.text)
                if result and isinstance(result, dict):
                    reviews[key] = result
                    review_count += 1
                    logger.info(
                        "review_script: director=%s score=%s issues=%d",
                        key,
                        result.get("overall_score", "?"),
                        len(result.get("issues", [])),
                    )
                else:
                    logger.warning("review_script: director=%s returned None/invalid", key)
                    reviews[key] = {}
            except Exception as exc:
                logger.warning("review_script: director=%s failed: %s", key, exc)
                reviews[key] = {}

        # --- Step 2: synthesise reviews into a revised script ---
        try:
            mode = source.get("style", "dialogue")
            mc_gender = source.get("mc_gender", "male")
            if mode != "solo":
                # solo 区間を特定できないレビュー版は dialogue のレビューに使わない（synthesis は非致命で停止）。
                require_dialogue_safe(
                    load_prompt_template("review_synthesize", program_id=program_id).content,
                    "review_synthesize",
                )
            rendered_synthesis = render_prompt(
                "review_synthesize",
                {
                    "original_script_json": script_json_str,
                    "article_summaries_json": article_summaries_json,
                    "mode": mode,
                    "mc_gender": mc_gender,
                    "genius_review": json.dumps(reviews.get("genius", {}), ensure_ascii=False, indent=2),
                    "beginner_review": json.dumps(reviews.get("beginner", {}), ensure_ascii=False, indent=2),
                    "worried_review": json.dumps(reviews.get("worried", {}), ensure_ascii=False, indent=2),
                    "positive_review": json.dumps(reviews.get("positive", {}), ensure_ascii=False, indent=2),
                    "radio_review": json.dumps(reviews.get("radio", {}), ensure_ascii=False, indent=2),
                },
                program_id=program_id,
            )
            synth_prompt = "\n\n".join((
                _apply_review_solo_policy(rendered_synthesis.text, mode),
                format_cast_personas(persona_profile),
            ))
            synth_prompt += _build_contract_preservation_context(
                source,
                program_name=program_name,
                style=str(source.get("style", "dialogue")),
            )
            set_llm_context(
                client,
                phase="correction",
                episode_id=episode_id,
                prompt_version_id=rendered_synthesis.version_id,
            )
            synth_response = client.generate_json(synth_prompt)

            if synth_response and isinstance(synth_response.get("lines"), list) and synth_response["lines"]:
                revised_script = _build_revised_script(source, synth_response, program_profile=profile)
                if (len(profile.cast) > 1 if profile is not None else style != "solo"):
                    revised_script["lines"], contract_repairs = _restore_dialogue_contract(
                        source.get("lines", []),
                        revised_script["lines"],
                        program_name=program_name,
                    )
                revision_summary = str(synth_response.get("revision_summary", ""))
                lines_count = len(revised_script["lines"])

                output_script_path = os.path.join(output_dir, "script.json")
                Path(output_script_path).write_text(
                    json.dumps(revised_script, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                logger.info(
                    "review_script: revised script written lines=%d path=%s",
                    lines_count,
                    output_script_path,
                )
                revised = True
            else:
                logger.warning("review_script: synthesis returned invalid response; no script written")

        except Exception as exc:
            logger.warning("review_script: synthesis step failed: %s", exc)

    # --- Step 3: 掛け合いバランスの自動検査（非fatal）---
    # revised が書き出す最終行を対象に、2人目の質問偏重・一問一答の
    # 連続を検査する。solo（一人喋り）は対話が成立しないため対象外。
    dialogue_balance_issues: list[str] = []
    question_response_issues: list[str] = []
    has_dialogue = len(profile.cast) > 1 if profile is not None else style != "solo"
    if has_dialogue:
        dialogue_check_lines = revised_script["lines"] if (revised and revised_script) else source.get("lines", [])
        dialogue_balance_issues = (
            validator.dialogue_issues(dialogue_check_lines)
            if validator is not None
            else (
                check_dialogue_balance(dialogue_check_lines)
                if profile is None
                else check_dialogue_balance(
                    dialogue_check_lines,
                    ask_speaker=profile.cast[1].key,
                    response_speaker=profile.cast[0].key,
                    ask_label=profile.cast[1].name or profile.cast[1].role or profile.cast[1].key,
                    response_label=profile.cast[0].name or profile.cast[0].role or profile.cast[0].key,
                )
            )
        )
        question_response_issues = check_question_response_contract(dialogue_check_lines)
        if dialogue_balance_issues:
            logger.warning(
                "review_script: dialogue balance check found %d issue(s):\n%s",
                len(dialogue_balance_issues),
                "\n".join(f"  - {issue}" for issue in dialogue_balance_issues),
            )
        if question_response_issues:
            logger.warning(
                "review_script: question response check found %d issue(s):\n%s",
                len(question_response_issues),
                "\n".join(f"  - {issue}" for issue in question_response_issues),
            )

    # --- Step 4: 記事境界transitionの複文混入チェック（BEE-661/BEE-662）---
    # レビューLLMの再統合（review_synthesize.md）が新たに複文混在のtransitionを
    # 生成し直した場合、そのままでは呼び出し元（orchestrate.py / radio_pipeline.py /
    # app/api/generate.py）が全て「revised=True なら output_dir/script.json を
    # 本番の script.json へ上書きコピーする」という同一の判定パターンで動いており、
    # 壊れたtransitionを含むレビュー後台本がそのまま最終成果物として採用されて
    # しまう（CodeReviewer must指摘）。
    #
    # レビュー工程は次の記事の正しいトピックを持たないため安全な置換文を
    # 再構成できない（check_transition_integrity のコメント参照）。そのため
    # ここでは「壊れたレビュー版を採用させない」安全策として revised を False に
    # 落とし、呼び出し元に生成工程が既に安全化済みの script.json（_ensure_transitions()
    # 適用済み）を維持させる。output_dir/script.json 自体は診断用にそのまま残す。
    transition_check_lines = revised_script["lines"] if (revised and revised_script) else source.get("lines", [])
    transition_integrity_issues = check_transition_integrity(
        transition_check_lines,
        program_profile=profile,
    )
    if transition_integrity_issues:
        logger.warning(
            "review_script: transition integrity check found %d issue(s):\n%s",
            len(transition_integrity_issues),
            "\n".join(f"  - {issue}" for issue in transition_integrity_issues),
        )
        if revised:
            logger.warning(
                "review_script: rejecting reviewed script due to transition integrity "
                "issues; forcing revised=False so callers keep the pre-review "
                "script.json instead of adopting %s",
                os.path.join(output_dir, "script.json"),
            )
            revised = False

    # 掛け合いの台本が単一話者へ戻る修正は採用しない（BEE-554）。
    # 元の台本の話者が修正版で欠けた場合は transition と同じく revised を False に落とす。
    source_speakers = {str(line.get("speaker")) for line in source.get("lines", []) if isinstance(line, dict)}
    if revised and revised_script and len(source_speakers) > 1:
        revised_speakers = {str(line.get("speaker")) for line in revised_script["lines"]}
        if not source_speakers <= revised_speakers:
            logger.warning(
                "review_script: rejecting reviewed script because speakers %s are missing; "
                "forcing revised=False",
                sorted(source_speakers - revised_speakers),
            )
            revised = False

    # correction / merge 後の成果物にも Writer と同じ lint を必ず適用する。
    # ここでは既存のレビュー結果を捨てず、最終検証へ診断結果を渡す。
    post_review_lint_lines = revised_script["lines"] if (revised and revised_script) else source.get("lines", [])
    post_review_lint_issues = lint_script(
        post_review_lint_lines,
        program_name=program_name,
        expected_discussion_article_id=source.get("discussion_article_id"),
        program_profile=profile,
    )
    if commentary:
        post_review_lint_issues = [
            issue
            for issue in post_review_lint_issues
            if not any(f"[{code}]" in issue for code in COMMENTARY_IGNORED_LINT_CODES)
        ]
    if post_review_lint_issues:
        logger.warning(
            "review_script: post-review lint found %d issue(s):\n%s",
            len(post_review_lint_issues),
            "\n".join(f"  - {issue}" for issue in post_review_lint_issues),
        )

    # レビュー版が不採用でも、生成工程の台本が最終成果物になるため、
    # 最終的に採用される行を対象に記事再登場を必ず記録する。判定根拠が
    # 不十分な場合の自動削除・書き換えは行わず、review.jsonで確認可能にする。
    # review.jsonはレビュー工程の診断スナップショットであり、outro修復後の
    # synthesis対象を正とする最終判定はfinal_validation.jsonを参照する。
    article_recurrence: list[dict] = []
    try:
        from app.batch.final_validation import article_recurrence_issues

        article_recurrence = article_recurrence_issues(
            transition_check_lines, review_evidence,
            merge_related_mentions=not commentary and (profile is None or profile.kind == "radio"),
        )
    except Exception:
        logger.warning("review_script: article recurrence check failed", exc_info=True)

    # --- Save review.json ---
    _write_review_json(
        output_dir=output_dir,
        source_script_path=source_script_path,
        reviews=reviews,
        revision_summary=revision_summary,
        revised=revised,
        dialogue_balance_issues=dialogue_balance_issues,
        question_response_issues=question_response_issues,
        transition_integrity_issues=transition_integrity_issues,
        article_recurrence=article_recurrence,
        post_review_lint_issues=post_review_lint_issues,
        contract_repairs=contract_repairs,
    )

    return {
        "revised": revised,
        "review_count": review_count,
        "revision_summary": revision_summary,
        "lines_count": lines_count,
        "dialogue_balance_issues": dialogue_balance_issues,
        "question_response_issues": question_response_issues,
        "transition_integrity_issues": transition_integrity_issues,
        "post_review_lint_issues": post_review_lint_issues,
        "contract_repairs": contract_repairs,
        "article_recurrence": article_recurrence,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_revised_script(
    source: dict,
    response: dict,
    *,
    program_profile: ProgramProfile | None = None,
) -> dict:
    """Construct the final script dict from the LLM synthesis response."""
    is_commentary = "style" in source
    if is_commentary:
        title = source.get("title", "")
        subtitle = source.get("subtitle", "")
    else:
        title = str(response.get("title", source.get("title", "")))
        subtitle = str(response.get("subtitle", source.get("subtitle", "")))

    style = source.get("style") if is_commentary else None
    mc_gender = source.get("mc_gender") if is_commentary else None
    program_profile = program_profile or get_profile_by_id(
        str(source.get("program_profile_id", "")),
        style=str(style or "solo"),
        mc_gender=str(mc_gender or "male"),
    )
    allowed_speakers = (
        program_profile.speaker_keys
        if program_profile is not None
        else frozenset({"male", "female"})
    )

    script: dict = {
        "date": source.get("date", ""),
        "title": title,
        "subtitle": subtitle,
        "lines": [],
    }
    profile_id = source.get("program_profile_id") or (
        program_profile.id if program_profile is not None else None
    )
    if profile_id:
        script["program_profile_id"] = profile_id
    if source.get("discussion_article_id") is not None:
        script["discussion_article_id"] = source["discussion_article_id"]
    if isinstance(source.get("segments"), list):
        script["segments"] = source["segments"]
    if style:
        script["style"] = style
    if mc_gender:
        script["mc_gender"] = mc_gender

    profile_segments_by_kind: dict[str, list] = {}
    profile_segments_by_id = {}
    if program_profile is not None:
        for segment in program_profile.segments:
            profile_segments_by_kind.setdefault(segment.kind, []).append(segment)
            profile_segments_by_id[segment.id] = segment

    for line in response["lines"]:
        if not isinstance(line, dict):
            continue
        speaker = str(line.get("speaker", "male"))
        if program_profile is not None and len(program_profile.cast) == 1:
            speaker = program_profile.cast[0].key
        elif style == "solo" and mc_gender:
            speaker = mc_gender
        else:
            if speaker not in allowed_speakers:
                speaker = program_profile.cast[0].key if program_profile else "male"
        requested_segment = line.get("segment")
        requested_segment_obj = (
            profile_segments_by_id.get(requested_segment)
            if isinstance(requested_segment, str) else None
        )
        section_value = line.get("section")
        if section_value is None and requested_segment_obj is not None:
            section_value = requested_segment_obj.kind
        section = str(section_value if section_value is not None else "news")
        revised_line = {
            "speaker": speaker,
            "text": str(line.get("text", "")).strip(),
            "article_id": line.get("article_id"),
            "section": section,
            "delivery": line.get("delivery", "neutral"),
        }
        matches = profile_segments_by_kind.get(section, [])
        segment_id = requested_segment if requested_segment is not None else (
            matches[0].id if len(matches) == 1 else None
        )
        if segment_id is not None:
            revised_line["segment"] = segment_id
        script["lines"].append(revised_line)

    return script


def _write_review_json(
    output_dir: str,
    source_script_path: str,
    reviews: dict,
    revision_summary: str,
    revised: bool,
    dialogue_balance_issues: list[str] | None = None,
    question_response_issues: list[str] | None = None,
    transition_integrity_issues: list[str] | None = None,
    article_recurrence: list[dict] | None = None,
    post_review_lint_issues: list[str] | None = None,
    contract_repairs: list[str] | None = None,
) -> None:
    review_data = {
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "source_script_path": source_script_path,
        "reviews": reviews,
        "revision_summary": revision_summary,
        "revised": revised,
        "dialogue_balance_issues": dialogue_balance_issues or [],
        "question_response_issues": question_response_issues or [],
        "transition_integrity_issues": transition_integrity_issues or [],
        "post_review_lint_issues": post_review_lint_issues or [],
        "contract_repairs": contract_repairs or [],
        "article_recurrence": {
            "status": "review_required" if article_recurrence else "clear",
            "findings": article_recurrence or [],
            "auto_action": "none",
        },
    }
    review_path = os.path.join(output_dir, "review.json")
    try:
        Path(review_path).write_text(
            json.dumps(review_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        logger.info("review_script: review.json written to %s", review_path)
    except Exception as exc:
        logger.warning("review_script: failed to write review.json: %s", exc)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if len(sys.argv) < 3:
        print("Usage: review_script.py <source_script_path> <output_dir>", file=sys.stderr)
        sys.exit(1)

    result = review_script(sys.argv[1], sys.argv[2])
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result["revised"] else 1)
