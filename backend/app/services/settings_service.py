"""MVP番組設定の契約とSQLite永続化。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, replace
from typing import Any

from app.config import get_settings
from app.db.connection import get_db_connection

logger = logging.getLogger(__name__)

THEMES = frozenset({"technology", "business", "society", "sports", "entertainment", "general"})
DURATION_PRESETS = frozenset({"short", "normal", "long"})
DEFAULT_DURATION_PRESET = "normal"

# The selection pipeline can consume this contract without knowing the storage format.
DURATION_LIMITS: dict[str, dict[str, int]] = {
    "short": {"max_articles": 6, "min_importance_score": 4},
    "normal": {"max_articles": 5, "min_importance_score": 3},
    "long": {"max_articles": 14, "min_importance_score": 2},
}

CATEGORY_FEMALE_VOICE_COLUMN = "fishs2pro_category_female_voices"
FEMALE_MC_SAMPLE_TEXT = "こんにちは、ニュースの時間です。今日の主な話題をお伝えします。"
_FEMALE_MC_VOICE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


@dataclass(frozen=True)
class TopicSetting:
    """選定に使う関心トピック（有効なものだけを読み込む）。"""

    id: int
    name: str
    description: str
    weight: str  # "high" | "medium" | "low"


def topic_fingerprint(name: str, description: str) -> str:
    """判定結果が古いかを見分ける指紋。name または description が変わると変わる。"""
    return hashlib.sha256(f"{name}\n{description}".encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ProgramSettings:
    priority_themes: tuple[str, ...] = ()
    excluded_themes: tuple[str, ...] = ()
    duration_preset: str = DEFAULT_DURATION_PRESET
    max_articles: int | None = None
    min_importance_score: int | None = None
    topics: tuple[TopicSetting, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority_themes": list(self.priority_themes),
            "excluded_themes": list(self.excluded_themes),
            "duration_preset": self.duration_preset,
        }

    def generation_params(self) -> dict[str, Any]:
        """生成処理へ渡す安定した契約。保存形式を公開しない。"""
        params = {
            "priority_themes": list(self.priority_themes),
            "excluded_themes": list(self.excluded_themes),
            "topics": list(self.topics),
            **DURATION_LIMITS[self.duration_preset],
        }
        if self.max_articles is not None:
            params["max_articles"] = self.max_articles
        if self.min_importance_score is not None:
            params["min_importance_score"] = self.min_importance_score
        return params

    def applied_dict(self) -> dict[str, Any]:
        """Return configured fields plus the effective count and threshold."""
        params = self.generation_params()
        return {
            **self.to_dict(),
            "max_articles": params["max_articles"],
            "min_importance_score": params["min_importance_score"],
            "topics": [{"name": topic.name, "weight": topic.weight} for topic in self.topics],
        }


def validate_settings(
    priority_themes: list[str] | tuple[str, ...] | None = None,
    excluded_themes: list[str] | tuple[str, ...] | None = None,
    duration_preset: str = DEFAULT_DURATION_PRESET,
) -> ProgramSettings:
    priority = list(priority_themes or [])
    excluded = list(excluded_themes or [])
    if len(priority) > 3:
        raise ValueError("priority_themes must contain at most 3 items")
    for name, values in (("priority_themes", priority), ("excluded_themes", excluded)):
        if len(values) != len(set(values)):
            raise ValueError(f"{name} must not contain duplicates")
        if any(value not in THEMES for value in values):
            raise ValueError(f"{name} contains an unsupported theme")
    if set(priority) & set(excluded):
        raise ValueError("priority_themes and excluded_themes must not overlap")
    if duration_preset not in DURATION_PRESETS:
        raise ValueError("duration_preset must be one of: short, normal, long")
    return ProgramSettings(tuple(priority), tuple(excluded), duration_preset)


def default_settings() -> ProgramSettings:
    return ProgramSettings()


def _from_row(row: sqlite3.Row) -> ProgramSettings:
    try:
        return validate_settings(
            json.loads(row["priority_themes"]),
            json.loads(row["excluded_themes"]),
            row["duration_preset"],
        )
    except (TypeError, ValueError, json.JSONDecodeError, KeyError):
        # Corrupt legacy data must never break standard generation.
        return default_settings()


def get_settings_or_default() -> ProgramSettings:
    """設定取得に失敗しても標準生成可能な既定値を返す。"""
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT priority_themes, excluded_themes, duration_preset "
                "FROM user_settings WHERE id = 1"
            ).fetchone()
            settings = _from_row(row) if row else default_settings()
    except (sqlite3.Error, OSError):
        return default_settings()
    # トピックは別の取得として扱い、失敗しても既存の設定を既定値へ戻さない。
    return replace(settings, topics=_load_active_topics())


def _load_active_topics() -> tuple[TopicSetting, ...]:
    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT id, name, description, weight FROM user_topics "
                "WHERE is_active = 1 ORDER BY id"
            ).fetchall()
    except (sqlite3.Error, OSError):
        logger.warning("関心トピックを読み込めませんでした。トピックなしで続行します", exc_info=True)
        return ()
    return tuple(
        TopicSetting(row["id"], row["name"], row["description"], row["weight"]) for row in rows
    )


def save_settings(settings: ProgramSettings) -> ProgramSettings:
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO user_settings "
            "(id, priority_themes, excluded_themes, duration_preset, updated_at) "
            "VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(id) DO UPDATE SET priority_themes=excluded.priority_themes, "
            "excluded_themes=excluded.excluded_themes, duration_preset=excluded.duration_preset, "
            "updated_at=CURRENT_TIMESTAMP",
            (json.dumps(settings.priority_themes, ensure_ascii=False),
             json.dumps(settings.excluded_themes, ensure_ascii=False), settings.duration_preset),
        )
    return settings


def reset_settings() -> ProgramSettings:
    with get_db_connection() as conn:
        conn.execute("DELETE FROM user_settings WHERE id = 1")
    return default_settings()


# ---------------------------------------------------------------------------
# 音声（ボイス）設定 — AivisSpeech / VOICEVOX / Fish S2 Pro の男声・女声6項目。
# 未保存の項目は config.py の現在値をそのまま使う（DB到達不能時も同様）。
# ---------------------------------------------------------------------------

_VOICE_COLUMNS = (
    "aivispeech_speaker_male",
    "aivispeech_speaker_female",
    "voicevox_speaker_male",
    "voicevox_speaker_female",
    "fishs2pro_voice_male",
    "fishs2pro_voice_female",
)


@dataclass(frozen=True)
class VoiceSettings:
    aivispeech_speaker_male: int
    aivispeech_speaker_female: int
    voicevox_speaker_male: int
    voicevox_speaker_female: int
    fishs2pro_voice_male: str
    fishs2pro_voice_female: str

    def to_dict(self) -> dict[str, Any]:
        return {column: getattr(self, column) for column in _VOICE_COLUMNS}


def default_voice_settings() -> VoiceSettings:
    """config.py の現在値をそのまま返す（未保存時・DB到達不能時の既定値）。"""
    cfg = get_settings()
    return VoiceSettings(
        aivispeech_speaker_male=cfg.aivispeech_speaker_male,
        aivispeech_speaker_female=cfg.aivispeech_speaker_female,
        voicevox_speaker_male=cfg.voicevox_speaker_male,
        voicevox_speaker_female=cfg.voicevox_speaker_female,
        fishs2pro_voice_male=cfg.fishs2pro_voice_male,
        fishs2pro_voice_female=cfg.fishs2pro_voice_female,
    )


def validate_voice_settings(
    aivispeech_speaker_male: Any,
    aivispeech_speaker_female: Any,
    voicevox_speaker_male: Any,
    voicevox_speaker_female: Any,
    fishs2pro_voice_male: Any,
    fishs2pro_voice_female: Any,
) -> VoiceSettings:
    for name, value in (
        ("aivispeech_speaker_male", aivispeech_speaker_male),
        ("aivispeech_speaker_female", aivispeech_speaker_female),
        ("voicevox_speaker_male", voicevox_speaker_male),
        ("voicevox_speaker_female", voicevox_speaker_female),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer speaker id")
    for name, value in (
        ("fishs2pro_voice_male", fishs2pro_voice_male),
        ("fishs2pro_voice_female", fishs2pro_voice_female),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty voice name")
    return VoiceSettings(
        aivispeech_speaker_male=aivispeech_speaker_male,
        aivispeech_speaker_female=aivispeech_speaker_female,
        voicevox_speaker_male=voicevox_speaker_male,
        voicevox_speaker_female=voicevox_speaker_female,
        fishs2pro_voice_male=fishs2pro_voice_male,
        fishs2pro_voice_female=fishs2pro_voice_female,
    )


def _voice_settings_from_row(row: sqlite3.Row) -> VoiceSettings:
    defaults = default_voice_settings()
    values: dict[str, Any] = {}
    for column in _VOICE_COLUMNS:
        value = row[column]
        values[column] = value if value not in (None, "") else getattr(defaults, column)
    try:
        return validate_voice_settings(**values)
    except ValueError:
        # Corrupt legacy data must never break standard generation.
        return defaults


def get_voice_settings_or_default() -> VoiceSettings:
    """音声設定取得に失敗しても標準生成可能な既定値を返す。

    設定行・追加カラム・DB自体のいずれが読み取れなくても、項目ごとに
    config.py の既定値へフォールバックし、生成処理を止めない。
    """
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_VOICE_COLUMNS)} FROM user_settings WHERE id = 1"
            ).fetchone()
            return _voice_settings_from_row(row) if row else default_voice_settings()
    except (sqlite3.Error, OSError):
        return default_voice_settings()


def save_voice_settings(settings: VoiceSettings) -> VoiceSettings:
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO user_settings "
            "(id, aivispeech_speaker_male, aivispeech_speaker_female, "
            " voicevox_speaker_male, voicevox_speaker_female, "
            " fishs2pro_voice_male, fishs2pro_voice_female, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(id) DO UPDATE SET "
            "aivispeech_speaker_male=excluded.aivispeech_speaker_male, "
            "aivispeech_speaker_female=excluded.aivispeech_speaker_female, "
            "voicevox_speaker_male=excluded.voicevox_speaker_male, "
            "voicevox_speaker_female=excluded.voicevox_speaker_female, "
            "fishs2pro_voice_male=excluded.fishs2pro_voice_male, "
            "fishs2pro_voice_female=excluded.fishs2pro_voice_female, "
            "updated_at=CURRENT_TIMESTAMP",
            tuple(getattr(settings, column) for column in _VOICE_COLUMNS),
        )
    return settings


def resolve_tts_speakers(
    engine: str, voice_settings: VoiceSettings | None = None
) -> tuple[int, int] | tuple[str, str]:
    """生成処理向けに、指定TTSエンジンの保存済み話者値を返す。

    voice_settings 省略時は保存値（未保存項目はconfig.py既定値）を取得する。
    下位処理（synthesize_episode）へ明示的に話者値が渡された場合は、
    この関数の戻り値ではなく明示値が優先される既存契約は維持する
    （呼び出し側がこの関数の結果を明示引数として渡すのはその契約の範囲内）。
    """
    vs = voice_settings if voice_settings is not None else get_voice_settings_or_default()
    if engine == "drama3":
        # Drama 3 の話者は設定（環境変数）のみ。DB の保存値は持たない。
        cfg = get_settings()
        return cfg.drama3_voice_male, cfg.drama3_voice_female
    if engine == "fishs2pro":
        return vs.fishs2pro_voice_male, vs.fishs2pro_voice_female
    if engine == "voicevox":
        return vs.voicevox_speaker_male, vs.voicevox_speaker_female
    return vs.aivispeech_speaker_male, vs.aivispeech_speaker_female


def _candidate_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "voice_name": row["voice_name"],
        "display_name": row["display_name"],
        "sample_text": row["sample_text"],
        "is_active": bool(row["is_active"]),
    }


def get_female_mc_candidates(*, active_only: bool = False) -> list[dict[str, Any]]:
    """候補マスタを取得する。候補の有効性はDBの値だけを正とする。"""
    query = (
        "SELECT id, voice_name, display_name, sample_text, is_active "
        "FROM female_mc_candidates"
    )
    params: tuple[Any, ...] = ()
    if active_only:
        query += " WHERE is_active = 1"
    query += " ORDER BY voice_name"
    with get_db_connection() as conn:
        return [_candidate_to_dict(row) for row in conn.execute(query, params).fetchall()]


def get_female_mc_candidate(voice_name: str, *, active_only: bool = False) -> dict[str, Any] | None:
    query = (
        "SELECT id, voice_name, display_name, sample_text, is_active "
        "FROM female_mc_candidates WHERE voice_name = ?"
    )
    params: tuple[Any, ...] = (voice_name,)
    if active_only:
        query += " AND is_active = 1"
    with get_db_connection() as conn:
        row = conn.execute(query, params).fetchone()
    return _candidate_to_dict(row) if row else None


def _validate_female_mc_candidate(
    voice_name: Any,
    display_name: Any,
    sample_text: Any,
    is_active: Any,
) -> dict[str, Any]:
    if not isinstance(voice_name, str) or not _FEMALE_MC_VOICE_NAME_PATTERN.fullmatch(voice_name):
        raise ValueError("voice_name must contain only letters, numbers, dot, underscore, or hyphen")
    if not isinstance(display_name, str) or not display_name.strip() or len(display_name) > 100:
        raise ValueError("display_name must be a non-empty string of at most 100 characters")
    if not isinstance(sample_text, str) or not sample_text.strip() or len(sample_text) > 2000:
        raise ValueError("sample_text must be a non-empty string of at most 2000 characters")
    if not isinstance(is_active, bool):
        raise ValueError("is_active must be a boolean")
    return {
        "voice_name": voice_name,
        "display_name": display_name.strip(),
        "sample_text": sample_text.strip(),
        "is_active": is_active,
    }


def create_female_mc_candidate(
    voice_name: Any,
    display_name: Any,
    sample_text: Any = FEMALE_MC_SAMPLE_TEXT,
) -> dict[str, Any]:
    candidate = _validate_female_mc_candidate(voice_name, display_name, sample_text, True)
    with get_db_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO female_mc_candidates "
            "(voice_name, display_name, sample_text, is_active, updated_at) "
            "VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP)",
            (candidate["voice_name"], candidate["display_name"], candidate["sample_text"]),
        )
        candidate["id"] = cursor.lastrowid
    return candidate


def update_female_mc_candidate(voice_name: str, values: dict[str, Any]) -> dict[str, Any]:
    current = get_female_mc_candidate(voice_name)
    if current is None:
        raise KeyError(voice_name)
    candidate = _validate_female_mc_candidate(
        voice_name,
        values.get("display_name", current["display_name"]),
        values.get("sample_text", current["sample_text"]),
        values.get("is_active", current["is_active"]),
    )
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE female_mc_candidates SET display_name = ?, sample_text = ?, "
            "is_active = ?, updated_at = CURRENT_TIMESTAMP WHERE voice_name = ?",
            (
                candidate["display_name"], candidate["sample_text"],
                int(candidate["is_active"]), voice_name,
            ),
        )
    return get_female_mc_candidate(voice_name)  # type: ignore[return-value]


def female_mc_voice_catalog() -> list[dict[str, Any]]:
    """管理画面へ返す有効な女性MC候補を候補マスタから返す。"""
    return [
        {
            "value": item["voice_name"],
            "display_name": item["display_name"],
            "sample_text": item["sample_text"],
        }
        for item in get_female_mc_candidates(active_only=True)
    ]


def _normalize_category_female_voices(
    value: Any, *, reject_inactive: bool
) -> dict[str, str | None]:
    """カテゴリごとに割当を正規化する。

    保存時は ``reject_inactive=True`` で無効候補を拒否する。一方、既存の
    保存値を読むときは無効なカテゴリだけを None として扱い、有効な他カテゴリ
    の割当を保持する。
    """
    from app.services.episode_category_service import EPISODE_CATEGORIES

    if not isinstance(value, dict):
        raise ValueError("category_female_voices must be an object")

    valid_categories = set(EPISODE_CATEGORIES)
    unknown_categories = set(value) - valid_categories
    if unknown_categories and reject_inactive:
        raise ValueError(f"unsupported category: {sorted(unknown_categories)[0]}")

    active_voice_names = {
        item["voice_name"] for item in get_female_mc_candidates(active_only=True)
    }
    result: dict[str, str | None] = {}
    for category, voice in value.items():
        if category not in valid_categories:
            continue
        if voice is None or (isinstance(voice, str) and not voice.strip()):
            result[category] = None
            continue
        if not isinstance(voice, str):
            if reject_inactive:
                raise ValueError(f"unsupported female MC voice: {voice}")
            result[category] = None
            continue
        if voice not in active_voice_names:
            if not reject_inactive:
                result[category] = None
                continue
            raise ValueError(f"unsupported female MC voice: {voice}")
        result[category] = voice
    return result


def validate_category_female_voices(value: Any) -> dict[str, str | None]:
    """カテゴリ別女性MC割当を保存用に厳格検証する。"""
    return _normalize_category_female_voices(value, reject_inactive=True)


def get_category_female_voices_or_default() -> dict[str, str | None]:
    """保存済みカテゴリ設定を返す。DB障害・旧DBでは空の設定を返す。"""
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                f"SELECT {CATEGORY_FEMALE_VOICE_COLUMN} FROM user_settings WHERE id = 1"
            ).fetchone()
            if not row or not row[CATEGORY_FEMALE_VOICE_COLUMN]:
                return {}
            raw = json.loads(row[CATEGORY_FEMALE_VOICE_COLUMN])
            return _normalize_category_female_voices(raw, reject_inactive=False)
    except (sqlite3.Error, OSError, TypeError, ValueError, json.JSONDecodeError, KeyError):
        # 壊れた設定は生成を止めず、カテゴリ未設定と同じ既定値へ戻す。
        return {}


def save_category_female_voices(value: dict[str, str | None]) -> dict[str, str | None]:
    """カテゴリ別女性MC設定を検証して、既存の番組・音声設定を保持したまま保存する。"""
    normalized = validate_category_female_voices(value)
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO user_settings (id, fishs2pro_category_female_voices, updated_at) "
            "VALUES (1, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(id) DO UPDATE SET "
            "fishs2pro_category_female_voices=excluded.fishs2pro_category_female_voices, "
            "updated_at=CURRENT_TIMESTAMP",
            (json.dumps(normalized, ensure_ascii=False),),
        )
    return normalized


def get_effective_female_mc_default_voice(fallback_voice: str | None = None) -> str:
    """候補マスタの有効状態に沿ったFish S2 Pro女性MCの実効既定値を返す。"""
    active_candidates = get_female_mc_candidates(active_only=True)
    requested_voice = (fallback_voice or "").strip()
    active_names = {item["voice_name"] for item in active_candidates}
    if requested_voice in active_names:
        return requested_voice
    if active_candidates:
        return active_candidates[0]["voice_name"]
    return requested_voice


def resolve_category_female_voice(
    categories: list[str] | tuple[str, ...] | None,
    *,
    available_voices: set[str] | list[str] | tuple[str, ...] | None = None,
    fallback_voice: str | None = None,
) -> str:
    """新規Fish S2 Pro生成用にカテゴリから女性MCを解決する。

    ``available_voices`` を渡した場合は、保存済み割当が現在のFish S2 Pro
    に存在するときだけ採用する。不在・未設定時は全体の既定女性MCへ戻す。
    通信失敗時は呼び出し側が空集合を渡すことで安全にフォールバックできる。
    """
    settings = get_voice_settings_or_default()
    default_voice = get_effective_female_mc_default_voice(
        fallback_voice if fallback_voice is not None else settings.fishs2pro_voice_female
    )
    assignments = get_category_female_voices_or_default()
    selected: str | None = None
    for category in categories or ():
        voice = assignments.get(category)
        if isinstance(voice, str):
            selected = voice
            break

    if selected is None:
        return default_voice
    if available_voices is None or selected in set(available_voices):
        return selected
    return default_voice


_JAPANESE_DISPLAY_NAME_PATTERN = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]"
)


def resolve_female_mc_display_name(
    voice_name: str | None,
) -> str | None:
    """保存済みの実使用voice_nameから、日本語表示名だけを解決する。

    voice_nameは生成時点の値を使い、表示名のみ現在の候補マスタから取得する。
    候補が無効化されても過去エピソードの実績表示を維持するため、候補の
    ``is_active`` は判定に使わない。候補名や英語表示名は公開APIへ返さず、
    日本語文字を含まない表示名は ``None`` とする。
    """
    if not isinstance(voice_name, str) or not voice_name.strip():
        return None
    candidate = get_female_mc_candidate(voice_name.strip())
    if not candidate:
        return None
    display_name = candidate.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        return None
    if not _JAPANESE_DISPLAY_NAME_PATTERN.search(display_name):
        return None
    return display_name.strip()


# ---------------------------------------------------------------------------
# 関心トピック（パーソナル選定）— 仕様 §4〜§6。判定と選定への反映は別Issue。
# ---------------------------------------------------------------------------

TOPIC_WEIGHTS = frozenset({"high", "medium", "low"})
TOPIC_MAX_COUNT = 20
TOPIC_NAME_MAX_LENGTH = 40
TOPIC_DESCRIPTION_MAX_LENGTH = 200


class TopicNameConflictError(ValueError):
    """同名（大文字小文字を区別しない）のトピックが既にある。"""


def _topic_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "weight": row["weight"],
        "is_active": bool(row["is_active"]),
    }


def topic_name_key(name: str) -> str:
    """同名判定用のキー。全角半角・大文字小文字（非ASCIIを含む）を同一視する。"""
    return unicodedata.normalize("NFKC", name).casefold()


def _validate_user_topic(name: Any, description: Any, weight: Any, is_active: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= TOPIC_NAME_MAX_LENGTH:
        raise ValueError(f"name must be 1 to {TOPIC_NAME_MAX_LENGTH} characters after trimming")
    # 説明は入力のまま長さを判定する（末尾の空白で上限を回避させない）。
    if not isinstance(description, str) or len(description) > TOPIC_DESCRIPTION_MAX_LENGTH:
        raise ValueError(f"description must be at most {TOPIC_DESCRIPTION_MAX_LENGTH} characters")
    if weight not in TOPIC_WEIGHTS:
        raise ValueError("weight must be one of: high, medium, low")
    if not isinstance(is_active, bool):
        raise ValueError("is_active must be a boolean")
    return {
        "name": name.strip(),
        "description": description.strip(),
        "weight": weight,
        "is_active": is_active,
    }


def get_user_topics() -> list[dict[str, Any]]:
    """トピック一覧を返す。DB取得に失敗しても空配列を返し、生成を止めない。"""
    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT id, name, description, weight, is_active FROM user_topics ORDER BY id"
            ).fetchall()
    except (sqlite3.Error, OSError):
        logger.warning("関心トピックを読み込めませんでした。空の一覧として扱います", exc_info=True)
        return []
    return [_topic_to_dict(row) for row in rows]


def create_user_topic(name: Any, description: Any, weight: Any, is_active: Any = True) -> dict[str, Any]:
    topic = _validate_user_topic(name, description, weight, is_active)
    try:
        with get_db_connection() as conn:
            # 件数の確認と追加を1文で行い、同時追加でも上限を超えないようにする。
            cursor = conn.execute(
                "INSERT INTO user_topics (name, name_key, description, weight, is_active, updated_at) "
                "SELECT ?, ?, ?, ?, ?, CURRENT_TIMESTAMP "
                "WHERE (SELECT COUNT(*) FROM user_topics) < ?",
                (topic["name"], topic_name_key(topic["name"]), topic["description"], topic["weight"],
                 int(topic["is_active"]), TOPIC_MAX_COUNT),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"topics must contain at most {TOPIC_MAX_COUNT} items")
            topic["id"] = cursor.lastrowid
    except sqlite3.IntegrityError as exc:
        raise TopicNameConflictError("topic name already exists") from exc
    return topic


def update_user_topic(topic_id: int, name: Any, description: Any, weight: Any, is_active: Any) -> dict[str, Any]:
    topic = _validate_user_topic(name, description, weight, is_active)
    try:
        with get_db_connection() as conn:
            cursor = conn.execute(
                "UPDATE user_topics SET name = ?, name_key = ?, description = ?, weight = ?, is_active = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (topic["name"], topic_name_key(topic["name"]), topic["description"], topic["weight"],
                 int(topic["is_active"]), topic_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(topic_id)
    except sqlite3.IntegrityError as exc:
        raise TopicNameConflictError("topic name already exists") from exc
    return {"id": topic_id, **topic}


def delete_user_topic(topic_id: int) -> None:
    """トピックと判定キャッシュを同一トランザクションで削除する（外部キーは無効のため明示削除）。"""
    with get_db_connection() as conn:
        conn.execute("DELETE FROM article_topic_matches WHERE topic_id = ?", (topic_id,))
        cursor = conn.execute("DELETE FROM user_topics WHERE id = ?", (topic_id,))
        if cursor.rowcount == 0:
            # 例外で接続を抜けるため、上の判定キャッシュの削除もロールバックされる。
            raise KeyError(topic_id)
