"""Profile-aware script checks shared by generation, review and final validation."""

from __future__ import annotations

import re
from typing import Any

from app.batch.script_structure import merge_related_mention_blocks
from app.programs.profiles import ProgramProfile, validate_program_profile


# Radio programs repeat transition -> news once per article, so these kinds are
# judged per contiguous block rather than as one program-wide total.
_RADIO_REPEATABLE_KINDS = frozenset({"transition", "news"})
# A repeatable kind that may be absent (the first article needs no transition).
_RADIO_OPTIONAL_KINDS = frozenset({"transition"})
# A radio news block this short (but below min_lines) is broadcastable, so it is
# reported as a warning instead of a critical issue (BEE-699).
_RADIO_SHORT_NEWS_MIN_LINES = 2


class ScriptValidator:
    """Run profile-specific checks while retaining legacy checker adapters."""

    def __init__(self, profile: ProgramProfile):
        validate_program_profile(profile)
        self.profile = profile

    def validate_structure(self, lines: list[Any]) -> list[dict[str, Any]]:
        """Check allowed speakers, segment order and configured line bounds."""
        issues: list[dict[str, Any]] = []
        allowed = self.profile.speaker_keys
        segments_by_kind: dict[str, list[Any]] = {}
        for item in self.profile.segments:
            segments_by_kind.setdefault(item.kind, []).append(item)
        segment_by_id = {segment.id: segment for segment in self.profile.segments}
        has_repeated_kinds = any(len(matches) > 1 for matches in segments_by_kind.values())
        has_any_profile_segments = any(
            isinstance(line, dict) and "segment" in line for line in lines
        )
        # Old fixed baselines have no segment metadata at all. Once a script
        # opts into segment IDs, validate every row and infer missing IDs from
        # section so partial metadata cannot disable the structural checks.
        has_profile_segments = not lines or has_any_profile_segments or has_repeated_kinds
        repeatable_ids = {
            segment.id for segment in self.profile.segments
            if self.profile.kind == "radio" and segment.kind in _RADIO_REPEATABLE_KINDS
        }
        # Articles repeat the span from the first to the last repeatable segment
        # in definition order. Order may step back only into a repeatable
        # segment while still inside that span; everything else stays monotonic.
        repeatable_orders = [s.order for s in self.profile.segments if s.id in repeatable_ids]
        span = (min(repeatable_orders), max(repeatable_orders)) if repeatable_orders else None
        blocks: list[tuple[str, str, list[int]]] = []
        current_segment_id: str | None = None
        current_kind: str | None = None
        current_indices: list[int] = []
        primary_orders: list[int] = []
        primary_ids: list[str] = []
        current_article_id: Any = None

        for index, line in enumerate(lines):
            if not isinstance(line, dict):
                continue
            speaker = line.get("speaker")
            if not isinstance(speaker, str) or speaker not in allowed:
                issues.append(self._issue(
                    "UNKNOWN_SPEAKER",
                    f"話者 {speaker!r} は番組「{self.profile.name}」に登録されていません",
                    [index],
                ))

            section = line.get("section")
            segment_id = line.get("segment")
            if section is not None and (not isinstance(section, str) or section not in segments_by_kind):
                issues.append(self._issue(
                    "UNKNOWN_SECTION",
                    f"section {section!r} は番組「{self.profile.name}」に定義されていません",
                    [index],
                ))
            if has_profile_segments and segment_id is not None:
                segment = segment_by_id.get(segment_id) if isinstance(segment_id, str) else None
            else:
                matches = segments_by_kind.get(section, []) if isinstance(section, str) else []
                segment = matches[0] if len(matches) == 1 else None
                if has_profile_segments and has_any_profile_segments and matches:
                    issues.append(self._issue(
                        "SEGMENT_MISSING",
                        f"{section}行 {index} に番組「{self.profile.name}」のsegment IDがありません",
                        [index],
                    ))
                elif has_profile_segments and has_repeated_kinds and len(matches) > 1:
                    issues.append(self._issue(
                        "SEGMENT_MISSING",
                        f"{section}行 {index} は同じ種別の複数セグメントに該当するためsegment IDが必要です",
                        [index],
                    ))
            if has_profile_segments and segment_id is not None and segment is None:
                issues.append(self._issue(
                    "UNKNOWN_SEGMENT",
                    f"セグメント {segment_id!r} は番組「{self.profile.name}」に定義されていません",
                    [index],
                ))
                matches = segments_by_kind.get(section, []) if isinstance(section, str) else []
                segment = matches[0] if len(matches) == 1 else None
            if segment is not None and segment.kind != section:
                issues.append(self._issue(
                    "SEGMENT_SECTION_MISMATCH",
                    f"セグメント {segment.id!r} の種別は {segment.kind!r} ですが section は {section!r} です",
                    [index],
                ))
            if segment is None:
                continue
            if (
                segment.speaker_keys
                and speaker not in segment.speaker_keys
                and isinstance(speaker, str)
                and speaker in allowed
            ):
                issues.append(self._issue(
                    "SEGMENT_SPEAKER",
                    f"{segment.kind}セグメントに話者 {speaker!r} は指定されていません",
                    [index],
                ))
            article_id = line.get("article_id")
            # Consecutive news rows of different articles are separate blocks
            # even without a transition between them. Rows without article_id
            # stay in the current block (boundary = last known article_id).
            new_article = (
                segment.kind == "news" and segment.id in repeatable_ids
                and current_segment_id == segment.id
                and article_id is not None and current_article_id is not None
                and article_id != current_article_id
            )
            if current_segment_id != segment.id:
                # A new segment ID starts a fresh block; do not inherit the
                # previous block's article_id.
                current_article_id = None
            if segment.kind == "news" and segment.id in repeatable_ids:
                current_article_id = article_id if article_id is not None else current_article_id
            else:
                current_article_id = None
            if current_segment_id != segment.id or new_article:
                if current_kind is not None:
                    blocks.append((current_segment_id or "", current_kind, current_indices))
                current_segment_id, current_kind, current_indices = segment.id, segment.kind, []
            current_indices.append(index)
            primary_orders.append(segment.order)
            primary_ids.append(segment.id)

        if current_kind is not None:
            blocks.append((current_segment_id or "", current_kind, current_indices))

        blocks = self._merge_related_mentions(lines, blocks, repeatable_ids)

        def order_broken() -> bool:
            for i in range(1, len(primary_orders)):
                prev, cur = primary_orders[i - 1], primary_orders[i]
                if cur >= prev:
                    continue
                if span and primary_ids[i] in repeatable_ids and span[0] <= prev <= span[1]:
                    continue
                return True
            return False

        if has_profile_segments and order_broken():
            indexes = [index for _, _, block_indices in blocks for index in block_indices]
            issues.append(self._issue(
                "SEGMENT_ORDER",
                f"番組「{self.profile.name}」のセグメント順序が定義と一致しません",
                indexes,
            ))

        for segment in self.profile.segments if has_profile_segments else ():
            if segment.id in repeatable_ids:
                block_list = [
                    block_indices for block_id, _, block_indices in blocks
                    if block_id == segment.id
                ]
                if not block_list and segment.kind not in _RADIO_OPTIONAL_KINDS:
                    issues.append(self._issue(
                        "SEGMENT_LINE_COUNT",
                        f"{segment.id}（{segment.kind}）セグメントがありません（1ブロック以上必要です）",
                        [],
                    ))
                for block_indices in block_list:
                    count = len(block_indices)
                    if segment.min_lines <= count <= segment.max_lines:
                        continue
                    message = (
                        f"{segment.id}（{segment.kind}）セグメントのブロックが{count}行です"
                        f"（1ブロックあたり{segment.min_lines}〜{segment.max_lines}行である必要があります）"
                    )
                    if (
                        segment.kind == "news"
                        and _RADIO_SHORT_NEWS_MIN_LINES <= count < segment.min_lines
                    ):
                        # The [WARN] prefix keeps the string-based lint path
                        # (lint_messages) classified as a warning as well.
                        issues.append(self._issue(
                            "SEGMENT_LINE_COUNT",
                            f"[WARN][SEGMENT_LINE_COUNT] {message}",
                            block_indices,
                            severity="warning",
                        ))
                        continue
                    issues.append(self._issue("SEGMENT_LINE_COUNT", message, block_indices))
                continue
            indices = [
                index for block_id, _, block_indices in blocks
                if block_id == segment.id for index in block_indices
            ]
            count = len(indices)
            if segment.min_lines <= count <= segment.max_lines:
                continue
            issues.append(self._issue(
                "SEGMENT_LINE_COUNT",
                f"{segment.id}（{segment.kind}）セグメントが{count}行です（{segment.min_lines}〜{segment.max_lines}行である必要があります）",
                indices,
            ))

        if len(self.profile.cast) == 1:
            issues.extend(self._solo_style_issues(lines))
        return issues

    @staticmethod
    def _merge_related_mentions(
        lines: list[Any], blocks: list[tuple[str, str, list[int]]], repeatable_ids: set[str],
    ) -> list[tuple[str, str, list[int]]]:
        """Fold A→B→A news blocks (no transition between) into one block of A."""
        def primary(indices: list[int]) -> Any:
            # A block with any row lacking article_id is never merged.
            ids = [lines[i].get("article_id") for i in indices]
            return None if None in ids else ids[0]

        ids = [
            primary(idx) if kind == "news" and seg in repeatable_ids else None
            for seg, kind, idx in blocks
        ]
        joinable = [
            i > 0 and ids[i] is not None and ids[i - 1] is not None
            and blocks[i][0] == blocks[i - 1][0]
            for i in range(len(blocks))
        ]
        merged: list[tuple[str, str, list[int]]] = []
        for group in merge_related_mention_blocks(ids, joinable):
            seg, kind, _ = blocks[group[0]]
            merged.append((seg, kind, [i for g in group for i in blocks[g][2]]))
        return merged

    def legacy_lint_issues(
        self, lines: list[Any], **legacy_options: Any,
    ) -> list[dict[str, Any]]:
        """Adapt the established string linter output to the structured issue shape."""
        from app.batch.generate_script import _lint_script_legacy
        from app.programs.prompt_builder import PromptBuilder

        legacy = _lint_script_legacy(
            lines,
            program_name=self.profile.name,
            **legacy_options,
        )
        if not PromptBuilder(self.profile).uses_legacy_prompt:
            legacy = [message for message in legacy if not self._is_legacy_discussion_layout_issue(message)]
        issues = [self.from_legacy_message(message) for message in legacy]
        issues.extend(self.validate_structure(lines))
        return self._dedupe(issues)

    @staticmethod
    def _is_legacy_discussion_layout_issue(message: str) -> bool:
        """Skip fixed discussion placement and length rules for custom profiles."""
        if message.startswith("discussion が全 news より前に挿入されています"):
            return True
        code_match = re.search(r"\[([^]]+)\]", message)
        return bool(code_match and code_match.group(1) in {
            "DISCUSSION_ARTICLE_POSITION",
            "DISCUSSION_LENGTH",
        })

    def validate(self, lines: list[Any], **legacy_options: Any) -> list[dict[str, Any]]:
        """Return machine-readable issues suitable for API and persisted reports."""
        issues = self.legacy_lint_issues(lines, **legacy_options)
        if len(self.profile.cast) > 1:
            from app.batch.review_script import check_question_response_contract

            dialogue_messages = self.dialogue_issues(lines)
            dialogue_messages.extend(check_question_response_contract(lines))
            issues.extend(self.from_legacy_message(message) for message in dialogue_messages)
        return self._dedupe(issues)

    def lint_messages(self, lines: list[Any], **legacy_options: Any) -> list[str]:
        """Return the historic linter messages for generation retry prompts."""
        return [issue["message"] for issue in self.validate(lines, **legacy_options)]

    @staticmethod
    def from_legacy_message(message: str) -> dict[str, Any]:
        warn = re.search(r"\[WARN\]\[([^]]+)\]", message)
        code_match = re.search(r"\[([^]]+)\]", message)
        code = warn.group(1) if warn else (code_match.group(1) if code_match else "LINT")
        line_indices = ScriptValidator._line_indices_from_message(message)
        dialogue_warning = code == "QA_RELAY" or code.endswith("_QUESTION_ONLY")
        nonfatal_contract_warning = code == "EXPLANATION_REPEAT"
        return {
            "code": code,
            "message": message,
            "line_indices": line_indices,
            "severity": (
                "warning"
                if warn or message.startswith("[WARN]") or dialogue_warning or nonfatal_contract_warning
                else "error"
            ),
        }

    @staticmethod
    def _line_indices_from_message(message: str) -> list[int]:
        """Extract all indexes from the legacy Japanese line-reference forms."""
        indices: list[int] = []
        marker = re.compile(r"(?:行(?:インデックス=)?|lines?\s*)\s*")
        for match in marker.finditer(message):
            tail = message[match.end():]
            bracketed = re.match(r"\[([\d,\s]+)\]", tail)
            if bracketed:
                indices.extend(int(value) for value in re.findall(r"\d+", bracketed.group(1)))
                continue
            range_match = re.match(r"(\d+)\s*[〜~]\s*(\d+)", tail)
            if range_match:
                start, end = map(int, range_match.groups())
                indices.extend(range(start, end + 1))
                continue
            joined = re.match(r"(\d+(?:\s*と\s*\d+)+)", tail)
            if joined:
                indices.extend(int(value) for value in re.findall(r"\d+", joined.group(1)))
                continue
            single = re.match(r"(\d+)", tail)
            if single:
                indices.append(int(single.group(1)))
        return list(dict.fromkeys(indices))

    def dialogue_issues(self, lines: list[dict[str, Any]]) -> list[str]:
        """Check question-heavy news blocks for profiles with multiple speakers."""
        if len(self.profile.cast) < 2:
            return []
        if self.profile.id in {"radio_news_neighbor", "radio_tech_news"}:
            from app.batch.review_script import check_dialogue_balance

            asker, responder = self.profile.cast[1], self.profile.cast[0]
            return check_dialogue_balance(
                lines,
                ask_speaker=asker.key,
                response_speaker=responder.key,
                ask_label=asker.name or asker.role or asker.key,
                response_label=responder.name or responder.role or responder.key,
            )
        asker, responder = self.profile.cast[1], self.profile.cast[0]
        issues: list[str] = []
        blocks: list[list[tuple[int, dict[str, Any]]]] = []
        current: list[tuple[int, dict[str, Any]]] = []
        for index, line in enumerate(lines):
            if line.get("section") == "news":
                current.append((index, line))
            elif current:
                blocks.append(current)
                current = []
        if current:
            blocks.append(current)

        from app.batch.review_script import _is_question

        for block in blocks:
            entries = [(index, line) for index, line in block if line.get("speaker") == asker.key]
            if entries and all(_is_question(str(line.get("text", ""))) for _, line in entries):
                indices = [index for index, _ in entries]
                issues.append(
                    f"[{asker.key.upper()}_QUESTION_ONLY] news行 {indices} の"
                    f"{asker.name or asker.role}発言が全て疑問文です。"
                    "感想・分析・別角度の提起など疑問文以外の発言を1行以上含めてください"
                )
            if len(block) >= 2 and len(entries) == 1:
                (question_index, question), (answer_index, answer) = block[-2:]
                if (
                    question.get("speaker") == asker.key
                    and _is_question(str(question.get("text", "")))
                    and answer.get("speaker") == responder.key
                ):
                    issues.append(
                        f"[QA_RELAY] news行 {question_index}〜{answer_index} が"
                        f"{asker.name or asker.role}の質問→{responder.name or responder.role}の回答"
                        "の1往復だけで終わっています。掛け合いを続けてください"
                    )
        return issues

    def _solo_style_issues(self, lines: list[Any]) -> list[dict[str, Any]]:
        conversational = re.compile(r"(?:でしょうか(?:ね)?|ですか[？?]?$|ですね[。！!]?$|ますね[。！!]?$)")
        issues = []
        for index, line in enumerate(lines):
            if not isinstance(line, dict):
                continue
            text = str(line.get("text", "") or "").strip()
            if text.endswith(("?", "？")) or conversational.search(text):
                issues.append(self._issue(
                    "SOLO_DIALOGUE_STYLE",
                    f"一人語りの行 {index} に自問や対話相手への相槌があります",
                    [index],
                ))
        return issues

    @staticmethod
    def _issue(
        code: str, message: str, line_indices: list[int], severity: str = "error",
    ) -> dict[str, Any]:
        return {
            "code": code,
            "message": message,
            "line_indices": line_indices,
            "severity": severity,
        }

    @staticmethod
    def _dedupe(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        found: set[tuple[str, str, tuple[int, ...]]] = set()
        result = []
        for issue in issues:
            key = (issue["code"], issue["message"], tuple(issue["line_indices"]))
            if key not in found:
                found.add(key)
                result.append(issue)
        return result
