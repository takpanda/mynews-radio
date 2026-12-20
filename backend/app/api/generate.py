"""Broadcast generation endpoint (POST /generate) - async background execution."""

import json
import logging
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Generator

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.batch.generate_commentary_script import generate_commentary_script
from app.batch.final_validation import (
    FINAL_VALIDATION_PHASE,
    human_review_message,
    validate_final_script_file,
)
from app.batch.radio_pipeline import PipelineResult, run_radio_pipeline
from app.batch.synthesize_voicevox import synthesize_episode
from app.batch.build_episode import build_episode
from app.batch.review_script import review_script
from app.audit import finalize_audit_log
from app.auth import require_owner_session
from app.config import DISABLED_TTS_ENGINES, get_settings, resolve_default_tts_engine
from app.db.connection import get_db_connection
from app.services.article_service import ArticleService
from app.services.episode_service import EpisodeService
from app.services.dgx_busy import run_with_dgx_busy
from app.services.thumbnail_service import start_thumbnail_generation
from app.services.telegram_notifier import notify_failure, notify_success
from app.services.hatena_fetcher import _validate_url_public, fetch_article_by_url
from app.services.settings_service import ProgramSettings, get_settings_or_default, resolve_tts_speakers, validate_settings
from app.services.generation_control import (
    GenerationControlError, JobClaim, bind_episode, claim_job, dispatch_job, finish_job,
)
from app.services.verified_client_ip import get_verified_client_ip
from app.services.llm_provider import (
    LlmProviderValidationError,
    resolve_pipeline_llm_selection,
    validate_provider_model,
)
from app.programs.profiles import ProgramProfile, get_default_profile, profile_voice_overrides
from app.programs.serialization import (
    load_program_profile,
    program_profile_from_definition,
    program_profile_to_definition,
)

logger = logging.getLogger(__name__)

router = APIRouter()
TTS_ENGINES = {"voicevox", "aivispeech", "fishs2pro", "drama3"}
DISABLED_TTS_MESSAGE = "この TTS エンジンは現在無効です。Drama 3 または Fish S2 Pro を指定してください。"


def _resolve_tts_engine(request_engine: str | None, default_engine: str) -> str:
    """無効な明示指定は拒否し、それ以外は有効な既定エンジンへ解決する。"""
    if request_engine in DISABLED_TTS_ENGINES:
        raise ValueError(DISABLED_TTS_MESSAGE)
    if request_engine in TTS_ENGINES:
        return request_engine
    return resolve_default_tts_engine(default_engine)


def _active_generation_job_id(episode_id: int) -> int | None:
    """episode_idに紐づく直近の生成ジョブIDを返す（詳細ログ(BEE-718)のgeneration_job_id用、best-effort）。

    pipeline呼び出し口(_run_pipeline_with_audit等)はテストから2引数の
    差し替え関数(monkeypatch)で置き換えられるため、job_idをpipelineの
    シグネチャへ引数として追加せず、ここでDBから引き直す。
    """
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT id FROM generation_jobs WHERE episode_id = ? ORDER BY id DESC LIMIT 1",
                (episode_id,),
            ).fetchone()
            return row["id"] if row else None
    except Exception:
        logger.exception("generation_job_idの取得に失敗しました episode_id=%d", episode_id)
        return None


def _finish_generation_job(job_id: int, success: bool, *, dispatch: bool) -> JobClaim | None:
    """ジョブを終端化し、必要な場合だけdispatcherへ通知する。"""
    return finish_job(job_id, success, dispatch=dispatch)


def _get_generate_rate_limit() -> str:
    return get_settings().generate_rate_limit


def _rate_limit_key(request: Request) -> str:
    """管理セッション単位で制限し、共有プロキシIPで利用者を束ねない。"""
    token = request.cookies.get("admin_session")
    return f"session:{token}" if token else get_remote_address(request)


limiter = Limiter(key_func=_rate_limit_key)


def _client_ip(request: Request) -> str:
    return get_verified_client_ip(request)


def verify_api_key(authorization: str | None = Header(None)) -> None:
    settings = get_settings()
    if not settings.api_key:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    token = authorization[7:]
    if token != settings.api_key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def require_admin_key(authorization: str | None = Header(None)) -> None:
    settings = get_settings()
    if not settings.api_key:
        raise HTTPException(
            status_code=503,
            detail="Admin API requires API_KEY to be configured",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    token = authorization[7:]
    if token != settings.api_key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


DEFAULT_EPISODES_DIR = os.environ.get("EPISODES_DIR", "data/episodes")
VALID_GENDERS = {"male", "female"}
RADIO_PROGRAM_NEWS_SOURCES = {
    "radio_tech_news": "hatena_bookmark",
    "radio_news_neighbor": "hatena_hotentry_all",
}

PHASE_SEQUENCE = {
    "start": {"step_index": 0, "step_total": 6, "step_label": "開始"},
    "import": {"step_index": 1, "step_total": 6, "step_label": "記事取得"},
    "summarize": {"step_index": 2, "step_total": 6, "step_label": "要約"},
    "generate_script": {"step_index": 3, "step_total": 6, "step_label": "台本生成"},
    "review": {"step_index": 4, "step_total": 6, "step_label": "レビュー"},
    "review_done": {"step_index": 4, "step_total": 6, "step_label": "レビュー"},
    "final_validation": {"step_index": 5, "step_total": 6, "step_label": "最終確認"},
    "human_review": {"step_index": 5, "step_total": 6, "step_label": "人間確認待ち"},
    "reviewed": {"step_index": 4, "step_total": 6, "step_label": "レビュー完了"},
    "synthesize": {"step_index": 5, "step_total": 6, "step_label": "音声合成"},
    "build": {"step_index": 6, "step_total": 6, "step_label": "音声統合"},
    "db": {"step_index": 6, "step_total": 6, "step_label": "保存"},
    "review_synthesize": {"step_index": 6, "step_total": 6, "step_label": "レビュー版音声合成"},
    "review_build": {"step_index": 6, "step_total": 6, "step_label": "レビュー版統合"},
    "review_complete": {"step_index": 6, "step_total": 6, "step_label": "レビュー版完了"},
    "complete": {"step_index": 6, "step_total": 6, "step_label": "完了"},
    "failed": {"step_index": 0, "step_total": 6, "step_label": "失敗"},
    # Commentary phases (step_total=6)
    "fetch_article": {"step_index": 1, "step_total": 6, "step_label": "記事取得"},
    "generate_commentary": {"step_index": 2, "step_total": 6, "step_label": "解説生成"},
}


def _has_female_speaker_line(script_path: str) -> bool:
    """台本に女性話者の行が実際に含まれているかを判定する。"""
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            script = json.load(f)
    except (OSError, json.JSONDecodeError, TypeError):
        return False

    if not isinstance(script, dict) or not isinstance(script.get("lines"), list):
        return False
    return any(
        isinstance(line, dict) and line.get("speaker") == "female"
        for line in script["lines"]
    )


def _format_sse(event: str, payload: dict) -> bytes:
    return (
        f"event: {event}\n"
        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    ).encode("utf-8")


def _build_error_payload(message: str, status: str = "error") -> dict:
    payload = {"phase": "failed", "status": status, "message": message}
    payload.update(PHASE_SEQUENCE["failed"])
    return payload


def _build_progress_payload(phase: str, message: str, status: str = "running", **extra: object) -> dict:
    payload = {"phase": phase, "status": status, "message": message}
    payload.update(PHASE_SEQUENCE.get(phase, {"step_index": 0, "step_total": 6, "step_label": phase}))
    payload.update(extra)
    return payload


class GenerateRequest(BaseModel):
    date: str = Field(description="放送日 (YYYY-MM-DD)")
    program_id: str | None = Field(default=None, description="生成に使用する番組ID")
    max_articles: int | None = Field(default=None, ge=1, le=50)
    duration_minutes: int | None = Field(default=None, ge=1, le=640)
    news_source: str = Field(default="hatena_bookmark", description="ニュースソース (hatena_bookmark | hatena_hotentry_all | yahoo_news)")
    tts_engine: str | None = Field(default=None, description="TTSエンジン (drama3 / fishs2pro)。未指定時はDrama 3を使用")
    url: str | None = Field(default=None, description="解説対象の記事URL（指定時はnews_sourceは無視）")
    style: str = Field(default="solo", description="解説スタイル (solo | dialogue)")
    mc_gender: str = Field(default="male", description="MC性別 (male | female)")
    settings_snapshot: dict[str, Any] | None = Field(default=None, description="生成開始時に適用する番組設定")
    llm_provider: str | None = Field(default=None, description="LLMプロバイダー")
    llm_model: str | None = Field(default=None, description="LLMモデル")
    summarize_provider: str | None = Field(default=None, description="要約用LLMプロバイダー")
    summarize_model: str | None = Field(default=None, description="要約用LLMモデル")
    content_provider: str | None = Field(default=None, description="台本生成・レビュー用LLMプロバイダー")
    content_model: str | None = Field(default=None, description="台本生成・レビュー用LLMモデル")

    @model_validator(mode="before")
    @classmethod
    def _normalize_phase_llm_aliases(cls, value: Any) -> Any:
        """Accept both concise and LLM-prefixed API field names."""
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        for field_name, alias in (
            ("summarize_provider", "summarize_llm_provider"),
            ("summarize_model", "summarize_llm_model"),
            ("content_provider", "content_llm_provider"),
            ("content_model", "content_llm_model"),
        ):
            if field_name not in normalized and alias in normalized:
                normalized[field_name] = normalized[alias]
        return normalized


def _resolve_program_profile(body: GenerateRequest) -> ProgramProfile:
    """Resolve and freeze a DB program, preserving legacy defaults on fallback."""
    expected_kind = "commentary" if body.url else "radio"
    if body.program_id is not None:
        try:
            with get_db_connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM programs WHERE id = ? AND is_active = 1",
                    (body.program_id,),
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=400, detail="program_id does not exist or is inactive")
                profile = load_program_profile(conn, body.program_id)
        except Exception as exc:
            if isinstance(exc, HTTPException):
                raise
            logger.exception("指定番組の定義をDBから取得できません program_id=%s", body.program_id)
            raise HTTPException(status_code=503, detail="Program definition is unavailable") from exc
        if profile is None:
            raise HTTPException(status_code=503, detail="Program definition is incomplete")
        if profile.kind != expected_kind:
            raise HTTPException(status_code=400, detail="program_id kind does not match the request")
        if profile.news_source == "url" and not body.url:
            raise HTTPException(status_code=400, detail="url is required for this program")
        return profile

    if expected_kind == "commentary":
        style = body.style if body.style in {"solo", "dialogue"} else "solo"
        mc_gender = body.mc_gender if body.mc_gender in VALID_GENDERS else "male"
        program_id = "commentary_dialogue" if style == "dialogue" else "commentary_solo"
    else:
        news_source = body.news_source if body.news_source in {"hatena_bookmark", "hatena_hotentry_all", "yahoo_news"} else "hatena_bookmark"
        style, mc_gender = None, "male"
        program_id = "radio_tech_news" if news_source == "hatena_bookmark" else "radio_news_neighbor"

    try:
        with get_db_connection() as conn:
            profile = load_program_profile(conn, program_id)
        if profile is not None:
            if expected_kind == "commentary" and style == "solo" and mc_gender == "female":
                # Keep the registered solo definition while adapting its single
                # speaker to the legacy female selection.
                original_key = profile.cast[0].key
                cast_member = replace(
                    profile.cast[0], key="female", mc_id="commentary_female",
                    voice_fishs2pro=None, voice_aivispeech=None, voice_voicevox=None,
                )
                segments = tuple(
                    replace(
                        segment,
                        speaker_keys=tuple("female" if key == original_key else key for key in segment.speaker_keys),
                    )
                    for segment in profile.segments
                )
                with get_db_connection() as conn:
                    mc = conn.execute(
                        "SELECT persona, voice_fishs2pro, voice_aivispeech, voice_voicevox "
                        "FROM mc_profiles WHERE id = 'commentary_female' AND is_active = 1"
                    ).fetchone()
                    if mc is not None:
                        cast_member = replace(
                            cast_member,
                            persona=mc["persona"],
                            voice_fishs2pro=mc["voice_fishs2pro"],
                            voice_aivispeech=mc["voice_aivispeech"],
                            voice_voicevox=mc["voice_voicevox"],
                        )
                profile = replace(
                    profile,
                    cast=(cast_member,),
                    segments=segments,
                    options=replace(profile.options, style="solo", mc_gender="female"),
                )
            return profile
    except Exception:
        logger.warning("番組定義DBを利用できないため既定Profileへフォールバックします", exc_info=True)

    if expected_kind == "commentary":
        return get_default_profile(kind="commentary", style=style, mc_gender=mc_gender)
    return get_default_profile(kind="radio", news_source=body.news_source)


def _episode_program_profile(episode_id: int) -> ProgramProfile | None:
    """Read the immutable definition captured when the episode was reserved."""
    episode = EpisodeService().get_episode(episode_id)
    raw = (episode or {}).get("program_snapshot")
    if not raw:
        return None
    if isinstance(raw, str):
        raw = json.loads(raw)
    return program_profile_from_definition(raw)


def _resolve_program_settings(
    profile: ProgramProfile | None,
    settings: ProgramSettings,
    request_max_articles: int | None,
) -> ProgramSettings:
    """Merge per-program selection rules with the legacy user settings."""
    if profile is None:
        return settings
    priority = profile.priority_themes if profile.priority_themes is not None else settings.priority_themes
    excluded = profile.excluded_themes if profile.excluded_themes is not None else settings.excluded_themes
    duration_preset = profile.duration_preset or settings.duration_preset
    try:
        resolved = validate_settings(priority, excluded, duration_preset)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Program selection rules are invalid") from exc
    max_articles = profile.max_articles
    if max_articles is None and profile.duration_preset is None:
        max_articles = request_max_articles
    min_importance_score = profile.min_importance_score
    return ProgramSettings(
        resolved.priority_themes,
        resolved.excluded_themes,
        duration_preset,
        max_articles,
        min_importance_score,
        # トピックは全体設定のみ（仕様 §4）。番組ごとの上書きは持たない。
        settings.topics,
    )


def _run_generation(episode_id: int, body: GenerateRequest) -> dict[str, Any] | PipelineResult | None:
    """Background pipeline that delegates to the shared radio pipeline."""

    service = EpisodeService()
    ep = service.get_episode(episode_id)
    seq = ep.get("seq", 0) if ep else 0

    program_profile = _episode_program_profile(episode_id)
    pipeline_max_articles = body.max_articles
    if (
        body.program_id is not None
        and program_profile is not None
        and (
            program_profile.max_articles is not None
            or program_profile.duration_preset is not None
        )
    ):
        pipeline_max_articles = program_profile.max_articles
    if body.program_id is not None and program_profile is not None and program_profile.news_source:
        news_source = program_profile.news_source
    elif body.program_id is not None and program_profile is not None:
        # Legacy definitions without source retain the existing ID based behavior.
        news_source = RADIO_PROGRAM_NEWS_SOURCES.get(program_profile.id, "hatena_hotentry_all")
    else:
        news_source = body.news_source if body.news_source in {"hatena_bookmark", "hatena_hotentry_all", "yahoo_news"} else "hatena_bookmark"
    logger.info("Background generation started: episode_id=%d date=%s seq=%d", episode_id, body.date, seq)

    def _progress(phase: str, message: str) -> None:
        service.update_episode_phase(episode_id, phase, message)

    result = run_radio_pipeline(
        episode_id,
        episode_date=body.date,
        news_source=news_source,
        seq=seq,
        max_articles=pipeline_max_articles,
        program_settings=_resolve_program_settings(
            program_profile if body.program_id is not None else None,
            validate_settings(**body.settings_snapshot)
            if body.settings_snapshot is not None
            else get_settings_or_default(),
            body.max_articles,
        ),
        tts_engine=_resolve_tts_engine(body.tts_engine, get_settings().default_tts_engine),
        default_episodes_dir=DEFAULT_EPISODES_DIR,
        progress_callback=_progress,
        llm_provider=body.llm_provider,
        llm_model=body.llm_model,
        summarize_provider=body.summarize_provider,
        summarize_model=body.summarize_model,
        content_provider=body.content_provider,
        content_model=body.content_model,
        generation_job_id=_active_generation_job_id(episode_id),
        program_profile=program_profile,
        program_id_selected=body.program_id is not None,
    )

    if result is None:
        logger.warning("[%d] radio pipeline returned None", episode_id)
    return result


# ---------------------------------------------------------------------------
# Commentary pipeline
# ---------------------------------------------------------------------------

def _run_commentary_generation(episode_id: int, body: GenerateRequest) -> None:
    """Background pipeline for URL-based commentary generation."""
    service: EpisodeService | None = None
    notification_sent = False
    seq = 0
    notification_title = f"解説 {body.date}"

    def _notify_failure(phase: str, error: object) -> None:
        nonlocal notification_sent
        if notification_sent:
            return
        notification_sent = True
        try:
            notify_failure(episode_id=episode_id, phase=phase, error=error)
        except Exception:
            logger.warning("[%d] Telegram failure notification could not be sent", episode_id)

    def _notify_success(title: str) -> None:
        nonlocal notification_sent
        if notification_sent:
            return
        notification_sent = True
        try:
            notify_success(title=title, episode_id=episode_id, seq=seq)
        except Exception:
            logger.warning("[%d] Telegram success notification could not be sent", episode_id)

    def _fail(phase: str, error: object) -> None:
        """Mark the episode failed and emit at most one best-effort notification."""
        if service is not None:
            service.update_episode_status(episode_id, "failed")
        _notify_failure(phase, error)

    try:
        service = EpisodeService()
        episode_date = body.date
        base_dir = os.path.join(DEFAULT_EPISODES_DIR, str(episode_id))

        Path(base_dir).mkdir(parents=True, exist_ok=True)

        style = body.style if body.style in {"solo", "dialogue"} else "solo"
        mc_gender = body.mc_gender if body.mc_gender in VALID_GENDERS else "male"
        program_profile = _episode_program_profile(episode_id)
        if program_profile is not None:
            style = program_profile.options.style or ("solo" if len(program_profile.cast) == 1 else "dialogue")
            mc_gender = program_profile.options.mc_gender or program_profile.cast[0].key
        logger.info(
            "Background commentary started: episode_id=%d date=%s url=%s style=%s mc_gender=%s",
            episode_id, episode_date, body.url, style, body.mc_gender,
        )

        # -- START --
        service.update_episode_phase(episode_id, "start", "解説の生成を準備しています…")
        logger.info("[%d] phase=start (commentary)", episode_id)

        # -- FETCH ARTICLE --
        service.update_episode_phase(episode_id, "fetch_article", "記事を取得しています…")
        article = fetch_article_by_url(body.url)
        if not article.get("text"):
            logger.error("Failed to fetch article from URL: %s", body.url)
            _fail("fetch_article", "記事の取得に失敗しました")
            return
        notification_title = str(article.get("title") or notification_title)

        # Upsert article to DB to get an article_id
        article_svc = ArticleService()
        created = article_svc.upsert_article(article)
        logger.info("Article upserted for URL: created=%s url=%s", created, body.url)

        # Re-fetch to get the article_id
        articles = article_svc.fetch_new_articles()
        article_id = None
        for a in articles:
            if a.get("url") == body.url:
                article_id = a["id"]
                break
        if article_id is None:
            # Fallback: fetch from DB by URL
            with get_db_connection() as conn:
                row = conn.execute(
                    "SELECT id FROM articles WHERE url = ?", (body.url,)
                ).fetchone()
                if row:
                    article_id = row["id"]
        if article_id is None:
            logger.error("Could not resolve article_id for URL: %s", body.url)
            _fail("fetch_article", "記事IDの取得に失敗しました")
            return

        article["id"] = article_id

        # -- GENERATE COMMENTARY SCRIPT --
        service.update_episode_phase(episode_id, "generate_commentary", "解説台本を生成しています…")
        script_path = os.path.join(base_dir, "script.json")
        llm_selection = resolve_pipeline_llm_selection(
            llm_provider=body.llm_provider,
            llm_model=body.llm_model,
            summarize_provider=body.summarize_provider,
            summarize_model=body.summarize_model,
            content_provider=body.content_provider,
            content_model=body.content_model,
        )
        try:
            content_llm = validate_provider_model(
                llm_selection.content_provider,
                llm_selection.content_model,
            )
        except Exception:
            logger.exception("commentary content LLM is unavailable")
            _fail("generate_commentary", "解説台本生成用LLMを利用できません")
            return
        line_count = run_with_dgx_busy(
            "generate_commentary",
            generate_commentary_script,
            script_path,
            article,
            style=style,
            mc_gender=mc_gender,
            program_profile=program_profile,
            llm_provider=content_llm.name,
            llm_model=content_llm.model,
        )

        if line_count <= 0:
            _fail("generate_commentary", "解説台本を生成できませんでした")
            return

        review_result: dict[str, Any] = {"revised": False, "review_count": 0}

        # -- REVIEW (quality gate) --
        service.update_episode_phase(episode_id, "review", "台本をレビューしています…")
        try:
            reviewed_episode_dir = os.path.join(base_dir, "review")
            Path(reviewed_episode_dir).mkdir(parents=True, exist_ok=True)
            Path(os.path.join(reviewed_episode_dir, "lines")).mkdir(exist_ok=True)
            review_result = run_with_dgx_busy(
                "review_script",
                review_script,
                script_path,
                reviewed_episode_dir,
                program_name="ニュースのとなり",
                commentary=True,
                llm_provider=content_llm.name,
                llm_model=content_llm.model,
                article=article,
                program_profile=program_profile,
            )
            logger.info(
                "review_script: revised=%s review_count=%d",
                review_result["revised"],
                review_result["review_count"],
            )
            service.update_episode_phase(episode_id, "review_done", "レビューが完了しました…")
        except Exception as exc:
            logger.warning("review_script failed (non-fatal): %s", exc)

        # -- BRANCH based on revised flag --
        if review_result.get("revised"):
            shutil.copy(os.path.join(reviewed_episode_dir, "script.json"), script_path)

            # Reviewで台本が変更された場合は、解説経路も音声合成前に
            # 共通の最終検証を通す。commentaryはsummaries.jsonを持たないため、
            # 取得済みの記事を検証根拠として渡す。
            service.update_episode_phase(
                episode_id, FINAL_VALIDATION_PHASE, "解説台本を最終確認しています…"
            )
            final_validation = validate_final_script_file(
                script_path,
                output_dir=base_dir,
                program_name="",
                article=article,
                commentary=True,
                prior_review_result=review_result,
                program_profile=program_profile,
            )
            if not final_validation["can_synthesize"]:
                reason = human_review_message(final_validation)
                service.hold_for_human_review(episode_id, reason)
                logger.error("[%d] commentary final validation requires human review: %s", episode_id, reason)
                _notify_failure("human_review", reason)
                return
            for warning in final_validation.get("warnings", []):
                logger.warning("[%d] commentary final validation warning: %s", episode_id, warning.get("message", warning))

        # -- TTS SETUP --
        settings = get_settings()
        tts_engine = _resolve_tts_engine(body.tts_engine, settings.default_tts_engine)
        tts_base_url = (
            settings.drama3_base_url if tts_engine == "drama3" else
            settings.fishs2pro_base_url if tts_engine == "fishs2pro" else
            settings.aivispeech_base_url if tts_engine == "aivispeech" else
            settings.voicevox_base_url
        )
        tts_speaker_male, tts_speaker_female = resolve_tts_speakers(tts_engine)
        speaker_overrides = (
            profile_voice_overrides(program_profile, tts_engine)
            if program_profile is not None else None
        )
        if speaker_overrides:
            tts_speaker_male = speaker_overrides.get("male", tts_speaker_male)
            tts_speaker_female = speaker_overrides.get("female", tts_speaker_female)

        # -- SYNTHESIZE TTS --
        service.update_episode_phase(episode_id, "synthesize", "音声を合成しています…")
        try:
            job_id = _active_generation_job_id(episode_id)
            success_count = run_with_dgx_busy("synthesize", synthesize_episode,
                base_dir,
                base_url=tts_base_url,
                speaker_male=tts_speaker_male,
                speaker_female=tts_speaker_female,
                tts_engine=tts_engine,
                episode_id=episode_id,
                generation_job_id=job_id,
                speaker_overrides=speaker_overrides,
            )
        except Exception:
            logger.exception("tts synthesis failed")
            _fail("synthesize", "音声合成に失敗しました")
            return

        if success_count <= 0:
            _fail("synthesize", "音声ファイルが生成されませんでした")
            return

        service.update_episode_mc_voice_name(
            episode_id,
            tts_speaker_female.strip()
            if tts_engine == "fishs2pro"
            and isinstance(tts_speaker_female, str)
            and tts_speaker_female.strip()
            and _has_female_speaker_line(script_path)
            else None,
        )

        # -- BUILD MP3 --
        service.update_episode_phase(episode_id, "build", "音声をまとめています…")
        ep_metadata = build_episode(base_dir, episode_id=episode_id, generation_job_id=job_id)
        if not ep_metadata:
            _fail("build", "音声ファイルの統合に失敗しました")
            return

        service.update_episode_audio_path(
            episode_id, ep_metadata.get("audio_path") or ""
        )

        # -- PERSIST ITEMS (before marking completed, so failure keeps episode in failed state) --
        try:
            with open(script_path, "r", encoding="utf-8") as f:
                script = json.load(f)
            for idx, line in enumerate(script.get("lines", []), start=1):
                aid = line.get("article_id")
                audio_generation_id = f"ep{episode_id}-seg{idx}"
                service.add_episode_item(
                    episode_id=episode_id,
                    article_id=int(aid) if aid is not None else None,
                    item_order=idx,
                    segment_text=line.get("text", ""),
                    audio_generation_id=audio_generation_id,
                )
        except Exception:
            logger.exception("failed to persist episode_items")
            _fail("persist", "番組データの保存に失敗しました")
            return

        service.complete_radio_episode_with_notification(episode_id)
        if script.get("title"):
            notification_title = str(script["title"])
        try:
            start_thumbnail_generation(
                episode_id,
                title=str(script.get("title") or notification_title),
                topic=str(script.get("subtitle") or script.get("topic") or article.get("title") or ""),
            )
        except Exception:
            logger.exception("[%d] failed to start thumbnail generation", episode_id)
        _notify_success(notification_title)
        service.update_episode_phase(episode_id, "complete", "解説の生成が完了しました")
        logger.info("[%d] commentary completed successfully", episode_id)

    except Exception:
        if service is not None:
            current = service.get_episode(episode_id)
            current_status = current["status"] if current else None
            if current_status not in {"completed", "failed"}:
                logger.exception("[%d] commentary generation failed unexpectedly", episode_id)
                _fail("unknown", "解説生成に失敗しました")
        else:
            logger.exception("[%d] commentary generation failed before service init", episode_id)
            _notify_failure("unknown", "解説生成に失敗しました")


@router.post("/generate", summary="番組を生成する（バックグラウンド実行）")
@limiter.limit(_get_generate_rate_limit)
def generate_episode(request: Request, body: GenerateRequest, owner_user_id: int = Depends(require_owner_session)) -> dict:
    """Creates episode record and returns JSON immediately; actual generation runs in background."""

    try:
        _resolve_tts_engine(body.tts_engine, get_settings().default_tts_engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Validate: mc_gender
    if body.program_id is None and body.mc_gender not in VALID_GENDERS:
        raise HTTPException(status_code=400, detail="mc_gender must be 'male' or 'female'")

    program_profile = _resolve_program_profile(body)

    if body.settings_snapshot is not None:
        try:
            validate_settings(**body.settings_snapshot)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"invalid settings_snapshot: {exc}") from exc

    llm_selection = resolve_pipeline_llm_selection(
        llm_provider=body.llm_provider,
        llm_model=body.llm_model,
        summarize_provider=body.summarize_provider,
        summarize_model=body.summarize_model,
        content_provider=body.content_provider,
        content_model=body.content_model,
    )
    if llm_selection.legacy_common:
        try:
            validate_provider_model(body.llm_provider, body.llm_model, preflight=True)
        except LlmProviderValidationError as exc:
            # Keep the existing common-selection contract for the UI.
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.message, "error_code": exc.code},
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"invalid llm selection: {exc}") from exc
    else:
        # Validate both phase-specific selections before reserving an episode.
        # An invalid selection must be reported to the caller instead of being
        # deferred to the background pipeline.
        for phase, provider, model in (
            ("summarize", llm_selection.summarize_provider, llm_selection.summarize_model),
            ("content", llm_selection.content_provider, llm_selection.content_model),
        ):
            try:
                validate_provider_model(provider, model, preflight=True)
            except LlmProviderValidationError as exc:
                return JSONResponse(
                    status_code=exc.status_code,
                    content={"detail": exc.message, "error_code": exc.code},
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"invalid {phase} llm selection: {exc}") from exc

    # Validate: url 指定時は style をチェック → SSRFチェック
    if body.url:
        if body.program_id is None and body.style not in {"solo", "dialogue"}:
            raise HTTPException(
                status_code=400,
                detail="style must be 'solo' or 'dialogue'",
            )
        try:
            _validate_url_public(body.url)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Access to internal network address is not allowed",
            )
        episode_type = "commentary"
    else:
        episode_type = "radio"

    idempotency_key = request.headers.get("Idempotency-Key")
    operation = "commentary" if body.url else "generate"
    try:
        claim = claim_job(
            owner_user_id, operation, idempotency_key or "",
            ({k: v for k, v in (body.model_dump() if hasattr(body, "model_dump") else body.dict()).items()
              if not (k in {
                  "llm_provider", "llm_model", "summarize_provider", "summarize_model",
                  "content_provider", "content_model",
              } and v is None)}),
            episode_date=body.date, episode_type=episode_type, source_url=body.url,
            client_ip=_client_ip(request), dispatch=False,
            program_id=program_profile.id,
            program_snapshot=json.dumps(program_profile_to_definition(program_profile), ensure_ascii=False),
        )
    except GenerationControlError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from exc
    if claim.duplicate:
        episode = EpisodeService().get_episode(claim.episode_id) if claim.episode_id else None
        return {"episode_id": claim.episode_id, "status": (episode or {}).get("status", "generating"), "message": "Existing generation job returned"}

    episode_id = claim.episode_id
    if episode_id is None:
        finish_job(claim.job_id, False)
        raise HTTPException(status_code=503, detail="Generation reservation failed")
    service = EpisodeService()
    logger.info("Episode record created: id=%d, date=%s", episode_id, body.date)
    service.update_episode_phase(
        episode_id, "start",
        "解説の生成を準備しています…" if episode_type == "commentary" else "番組の生成を準備しています…",
    )
    if claim.status == "waiting":
        service.update_episode_status(episode_id, "waiting")
        dispatch_job(claim.job_id)
        return {
            "episode_id": episode_id,
            "status": "waiting",
            "message": "Generation queued; it will start in FIFO order",
        }

    bind_episode(claim.job_id, episode_id)
    pipeline = _run_commentary_generation if episode_type == "commentary" else _run_generation
    import threading as _threading
    _threading.Thread(
        target=_run_pipeline_with_audit,
        args=(episode_id, body, pipeline, owner_user_id, operation, claim.job_id),
        daemon=True,
    ).start()
    msg = f"Commentary generation started for {body.url}" if episode_type == "commentary" else f"Episode generation started for {body.date}"
    return {
        "episode_id": episode_id,
        "status": "generating",
        "message": msg,
    }


def _run_pipeline_with_audit(
    episode_id: int, body: GenerateRequest, pipeline: callable, owner_user_id: int,
    operation: str, job_id: int, *, dispatch: bool = True,
) -> JobClaim | None:
    promoted = None
    pipeline_result = None
    try:
        pipeline_result = pipeline(episode_id, body)
    except Exception:
        logger.exception("generation pipeline failed for episode %d", episode_id)
    finally:
        status = (EpisodeService().get_episode(episode_id) or {}).get("status")
        success = status == "completed" or (
            status == "awaiting_review" and pipeline_result is PipelineResult.REVIEW_REQUIRED
        )
        try:
            finalize_audit_log(job_id, "success" if success else "failure", episode_id)
        except Exception:
            # 終了監査が失敗してもジョブをactiveのまま残さず、再実行可能な失敗へ遷移させる。
            logger.exception("failed to finalize audit log for generation job %d", job_id)
            success = False
        finally:
            promoted = _finish_generation_job(job_id, success, dispatch=dispatch)
    return promoted


def execute_queued_job(job, *, dispatch: bool = True) -> JobClaim | None:
    """ディスパッチャから呼ばれる、payload復元込みの共通実行入口。"""
    payload = json.loads(job["payload"] or "{}")
    operation = job["operation"]
    episode_id = job["episode_id"]
    owner_user_id = job["owner_user_id"]
    job_id = job["id"]
    if operation == "dry_run":
        from app.api.admin_dry_runs import execute_dry_run
        success = False
        try:
            success = execute_dry_run(job_id, payload)
        except Exception:
            logger.exception("dry-run generation failed: job_id=%d", job_id)
        finally:
            try:
                finalize_audit_log(job_id, "success" if success else "failure", None)
            except Exception:
                logger.exception("failed to finalize dry-run audit log: job_id=%d", job_id)
                success = False
            promoted = _finish_generation_job(job_id, success, dispatch=dispatch)
        return promoted
    if operation in {"generate", "commentary"}:
        body = GenerateRequest(**payload)
        pipeline = _run_commentary_generation if operation == "commentary" else _run_generation
        return _run_pipeline_with_audit(
            episode_id, body, pipeline, owner_user_id, operation, job_id, dispatch=dispatch,
        )
    if operation == "synthesize":
        body_payload = payload.get("body", payload)
        body = SynthesizeRequest(**body_payload)
        for _ in _stream_synthesize(episode_id, body, category_llm=payload.get("category_llm")):
            pass
        return _finalize_synthesis_job(job_id, episode_id, dispatch=dispatch)
    if operation == "daily":
        from app.batch.run_daily import run_daily_job
        success = False
        try:
            success = bool(run_daily_job(job))
        except Exception:
            logger.exception("daily generation job failed: job_id=%d", job_id)
            if episode_id is not None:
                try:
                    EpisodeService().update_episode_status(episode_id, "failed")
                except Exception:
                    logger.exception("failed to mark daily episode as failed: episode_id=%d", episode_id)
        finally:
            try:
                finalize_audit_log(job_id, "success" if success else "failure", episode_id)
            except Exception:
                logger.exception("failed to finalize audit log for daily job %d", job_id)
                success = False
            promoted = _finish_generation_job(job_id, success, dispatch=dispatch)
        return promoted
    if operation == "weekly_digest":
        from app.batch.weekly_digest import run_digest_job
        success = False
        try:
            success = bool(run_digest_job(job))
        except Exception:
            logger.exception("weekly digest job failed: job_id=%d", job_id)
            if episode_id is not None:
                try:
                    EpisodeService().update_episode_status(episode_id, "failed")
                except Exception:
                    logger.exception("failed to mark digest episode as failed: episode_id=%d", episode_id)
        finally:
            try:
                finalize_audit_log(job_id, "success" if success else "failure", episode_id)
            except Exception:
                logger.exception("failed to finalize audit log for digest job %d", job_id)
                success = False
            promoted = _finish_generation_job(job_id, success, dispatch=dispatch)
        return promoted
    raise ValueError(f"unsupported generation operation: {operation}")


class SynthesizeRequest(BaseModel):
    """音声合成リクエスト"""
    tts_engine: str | None = Field(default=None, description="TTSエンジン (drama3 / fishs2pro)。未指定時はDrama 3を使用")


def _persist_episode_categories(
    service: EpisodeService, episode_id: int, script_path: str, summaries_path: str, category_llm: dict[str, Any],
) -> None:
    try:
        from app.services.episode_category_service import select_episode_categories
        if category_llm.get("unavailable"):
            logger.warning("[%d] original content LLM is unknown; category selection skipped", episode_id)
            return
        provider = category_llm.get("provider")
        model = category_llm.get("model")
        if not provider:
            # 元のプロバイダーを特定できない場合は、既定値で代用せず選定しない。
            logger.warning("[%d] original content LLM provider is unknown; category selection skipped", episode_id)
            return
        categories = select_episode_categories(
            script_path,
            summaries_path,
            llm_provider=provider,
            llm_model=model,
            episode_id=episode_id,
        )
        if categories:
            service.update_episode_categories(episode_id, categories)
    except Exception:
        logger.warning("[%d] episode category persistence failed (non-fatal)", episode_id, exc_info=True)


def _stream_synthesize(
    episode_id: int, body: SynthesizeRequest, *, category_llm: dict[str, Any] | None = None,
) -> Generator[bytes, None, None]:
    """category_llm は管理者レビュー承認ジョブからのみ渡す。None（手動再合成）ではカテゴリを変更しない。"""
    service = EpisodeService()
    episode = service.get_episode(episode_id)
    if episode is None:
        yield _format_sse("error", _build_error_payload("エピソードが見つかりません"))
        return

    base_dir = os.path.join(DEFAULT_EPISODES_DIR, str(episode_id))
    script_path = os.path.join(base_dir, "script.json")

    if not os.path.isfile(script_path):
        yield _format_sse("error", _build_error_payload("台本ファイルが見つかりません"))
        return

    settings = get_settings()
    tts_engine = _resolve_tts_engine(body.tts_engine, settings.default_tts_engine)
    if tts_engine == "drama3":
        tts_base_url = settings.drama3_base_url
        tts_engine_label = "Drama 3"
    elif tts_engine == "fishs2pro":
        tts_base_url = settings.fishs2pro_base_url
        tts_engine_label = "Fish S2 Pro"
    elif tts_engine == "aivispeech":
        tts_base_url = settings.aivispeech_base_url
        tts_engine_label = "AivisSpeech"
    else:
        tts_base_url = settings.voicevox_base_url
        tts_engine_label = "VOICEVOX"
    tts_speaker_male, tts_speaker_female = resolve_tts_speakers(tts_engine)
    # 承認(approve)経由の合成でも、通常生成と同様に番組スナップショットのキャストボイスを反映する。
    try:
        program_profile = _episode_program_profile(episode_id)
    except (TypeError, ValueError, KeyError, AttributeError):
        logger.warning("[%d] program snapshot is invalid; using global TTS speakers", episode_id)
        program_profile = None
    speaker_overrides = (
        profile_voice_overrides(program_profile, tts_engine)
        if program_profile is not None else None
    )
    if speaker_overrides:
        tts_speaker_male = speaker_overrides.get("male", tts_speaker_male)
        tts_speaker_female = speaker_overrides.get("female", tts_speaker_female)

    service.update_episode_status(episode_id, "synthesizing")

    # 管理者レビューを経由した回は run_radio_pipeline のカテゴリ選定より前で中断するため、
    # 承認後の合成でも（編集後の台本で）選定する。失敗しても合成は継続し、既存値は空で上書きしない。
    # 手動の再合成（category_llm=None）は音声のみの操作なので、台本をLLMへ送らず既存カテゴリを維持する。
    if category_llm is not None and episode.get("type") == "radio":
        _persist_episode_categories(
            service, episode_id, script_path, os.path.join(base_dir, "summaries.json"), category_llm,
        )

    yield _format_sse("progress", _build_progress_payload("synthesize", f"音声を合成しています... ({tts_engine_label})", engine=tts_engine))
    job_id = _active_generation_job_id(episode_id)
    try:
        success_count = run_with_dgx_busy("synthesize", synthesize_episode,
            base_dir,
            base_url=tts_base_url,
            speaker_male=tts_speaker_male,
            speaker_female=tts_speaker_female,
            tts_engine=tts_engine,
            episode_id=episode_id,
            generation_job_id=job_id,
            speaker_overrides=speaker_overrides,
        )
    except Exception:
        logger.exception("tts synthesis failed for episode %d", episode_id)
        service.update_episode_status(episode_id, "failed")
        yield _format_sse("error", _build_error_payload(
            f"音声合成に失敗しました。{tts_engine_label} を確認してください。",
            status="tts_error",
        ))
        return

    if success_count <= 0:
        service.update_episode_status(episode_id, "failed")
        yield _format_sse("error", _build_error_payload(
            f"音声合成に失敗しました。{tts_engine_label} を確認してください。",
            status="tts_error",
        ))
        return

    service.update_episode_mc_voice_name(
        episode_id,
        tts_speaker_female.strip()
        if tts_engine == "fishs2pro"
        and isinstance(tts_speaker_female, str)
        and tts_speaker_female.strip()
        and _has_female_speaker_line(script_path)
        else None,
    )

    yield _format_sse("progress", _build_progress_payload("build", "音声ファイルを統合しています..."))
    ep_metadata = build_episode(base_dir, episode_id=episode_id, generation_job_id=job_id)
    if not ep_metadata:
        service.update_episode_status(episode_id, "failed")
        yield _format_sse("error", _build_error_payload("音声の統合に失敗しました", status="build_error"))
        return

    service.update_episode_audio_path(episode_id, ep_metadata.get("audio_path") or "")
    # コメンタリー回は既存の episode_items を保持する。通常ラジオ回のみ、週次ダイジェストが放送済み記事を拾えるよう完成確定の前に紐付けを保存する
    if episode.get("type") == "radio":
        try:
            service.replace_episode_items_from_script(episode_id, script_path)
        except Exception:
            logger.exception("[%d] failed to persist episode_items", episode_id)
            service.update_episode_status(episode_id, "failed")
            yield _format_sse("error", _build_error_payload("番組データの保存に失敗しました", status="persist_error"))
            return
    service.complete_radio_episode_with_notification(episode_id)
    notification_title = None
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            script = json.load(f)
        notification_title = script.get("title") if isinstance(script, dict) else None
    except Exception:
        logger.warning("[%d] failed to read script title for Telegram notification", episode_id)
    if not notification_title:
        try:
            program_snapshot = episode.get("program_snapshot")
            if isinstance(program_snapshot, str):
                program_snapshot = json.loads(program_snapshot)
            notification_title = (program_snapshot or {}).get("name")
        except Exception:
            logger.warning("[%d] failed to read program name for Telegram notification", episode_id)
        if not notification_title:
            notification_title = (
                "テックニュース"
                if episode.get("program_id") == "radio_tech_news"
                else "ニュースのとなり"
            )
    try:
        notify_success(
            title=str(notification_title),
            episode_id=episode_id,
            seq=episode.get("seq", 0),
        )
    except Exception:
        logger.warning("[%d] Telegram success notification could not be sent", episode_id)
    try:
        start_thumbnail_generation(episode_id)
    except Exception:
        logger.exception("[%d] failed to start thumbnail generation", episode_id)

    yield _format_sse(
        "complete",
        _build_progress_payload(
            "complete",
            f"音声が完成しました (id={episode_id}, lines={success_count})",
            status="completed",
            episode_id=episode_id,
            line_count=success_count,
        ),
    )


@router.post("/episodes/{episode_id}/synthesize", summary="既存エピソードの音声を生成する")
@limiter.limit(_get_generate_rate_limit)
def synthesize_episode_audio(episode_id: int, request: Request, body: SynthesizeRequest, owner_user_id: int = Depends(require_owner_session)) -> StreamingResponse:
    try:
        _resolve_tts_engine(body.tts_engine, get_settings().default_tts_engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    episode = EpisodeService().get_episode(episode_id)
    if episode is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    idempotency_key = request.headers.get("Idempotency-Key")
    try:
        claim = claim_job(
            owner_user_id, "synthesize", idempotency_key or "",
            {"episode_id": episode_id, "body": body.model_dump() if hasattr(body, "model_dump") else body.dict()},
            episode_id=episode_id,
            client_ip=_client_ip(request),
            dispatch=False,
        )
    except GenerationControlError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from exc
    if claim.duplicate:
        if claim.status == "active":
            event = "progress"
            payload = _build_progress_payload(
                "synthesize", "Existing synthesis job is still running", status="running", episode_id=episode_id,
                reused=True,
            )
        elif claim.status == "completed":
            event = "complete"
            payload = _build_progress_payload(
                "complete", "Existing synthesis job returned", status="completed", episode_id=episode_id
            )
        else:
            event = "error"
            payload = _build_error_payload("Existing synthesis job failed", status="failed")
            payload["episode_id"] = episode_id
        return StreamingResponse(iter([_format_sse(event, payload)]), media_type="text/event-stream")
    if claim.status == "waiting":
        EpisodeService().update_episode_status(episode_id, "waiting")
        dispatch_job(claim.job_id)
        return StreamingResponse(
            iter([_format_sse(
                "progress",
                _build_progress_payload(
                    "synthesize", "音声合成をキューで待機しています", status="waiting",
                    episode_id=episode_id,
                ),
            )]),
            media_type="text/event-stream",
        )
    return StreamingResponse(
        _stream_synthesize_with_audit(episode_id, body, owner_user_id, claim.job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


def _finalize_synthesis_job(job_id: int, episode_id: int, *, dispatch: bool = True) -> JobClaim | None:
    """Close the job before emitting a terminal SSE event.

    A client can disconnect as soon as it receives ``complete`` or ``error``.
    Keeping the completion update in the generator's finalizer would then leave
    it suspended before the next iteration.
    """
    status = (EpisodeService().get_episode(episode_id) or {}).get("status")
    success = status == "completed"
    try:
        finalize_audit_log(job_id, "success" if success else "failure", episode_id)
    except Exception:
        logger.exception("failed to finalize audit log for synthesis job %d", job_id)
        success = False

    try:
        promoted = _finish_generation_job(job_id, success, dispatch=dispatch)
    except Exception:
        # This makes an attempted completion distinguishable from a process
        # exit before this point.  Do not include request or credential data.
        logger.exception("failed to finish synthesis job %d; it may remain active", job_id)
        raise

    logger.info("synthesis job finalized: job_id=%d success=%s", job_id, success)
    return promoted


def _is_terminal_synthesis_event(payload: bytes) -> bool:
    return payload.startswith(b"event: complete\n") or payload.startswith(b"event: error\n")


def _stream_synthesize_with_audit(episode_id: int, body: SynthesizeRequest, owner_user_id: int, job_id: int) -> Generator[bytes, None, None]:
    finalized = False
    try:
        for payload in _stream_synthesize(episode_id, body):
            # The terminal SSE must be the last thing sent.  In particular the
            # UI returns from its reader as soon as it receives this event.
            if _is_terminal_synthesis_event(payload):
                finalized = True
                _finalize_synthesis_job(job_id, episode_id)
            yield payload
    finally:
        if not finalized:
            _finalize_synthesis_job(job_id, episode_id)


# ── file-based routes for /episodes and /health are mounted in main.py ──
