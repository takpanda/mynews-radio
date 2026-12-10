"""Telegram generation notifications.

通知は生成処理の結果を変更しない best-effort の副作用として扱う。
Bot token は設定からのみ読み込み、本文・ログ・例外へ含めない。
"""

import logging
import math
import re
import threading
import time
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

_MAX_ERROR_LENGTH = 240
# 有限リトライ設定。HTTP I/O とバックオフを含む実時間の期限
# TOTAL_DEADLINE_SECONDS を超えたら、送信処理から制御を返す。
TOTAL_DEADLINE_SECONDS = 40.0
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0  # 1s -> 2s の指数バックオフ
RETRY_AFTER_MAX_SECONDS = 5.0  # 429 の retry_after はこの秒数で切り詰める
REQUEST_TIMEOUT_SECONDS = 10.0
_BOT_URL_PATTERN = re.compile(r"/bot[^/\s\"']+/")


class _RedactBotTokenFilter(logging.Filter):
    """httpx の INFO リクエストログに含まれる Bot token 入り URL をマスクする。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if "/bot" in message:
            record.msg = _BOT_URL_PATTERN.sub("/bot[REDACTED]/", message)
            record.args = ()
        return True


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(f, _RedactBotTokenFilter) for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_RedactBotTokenFilter())

_SECRET_PATTERNS = (
    re.compile(r"(?i)(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?i)(api[_ -]?key|token|password|secret)\s*[:=]\s*[^\s,;]+"),
)


def sanitize_error(error: Any) -> str:
    """Return a short operator-safe error summary."""
    value = " ".join(str(error).split())
    configured_token = get_settings().telegram_bot_token
    if configured_token:
        value = value.replace(configured_token, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value[:_MAX_ERROR_LENGTH] or "不明なエラー"


def _retry_after_seconds(response: httpx.Response | None) -> float | None:
    """Telegram 429 の parameters.retry_after を取り出す（無ければ None）。"""
    try:
        value = response.json()["parameters"]["retry_after"]  # type: ignore[union-attr]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            return None
        return float(value)
    except Exception:
        return None


def _post_with_deadline(endpoint: str, payload: dict, timeout: float) -> httpx.Response:
    """httpx.post を実時間の期限付きで実行する。

    httpx の timeout は接続/読み取り等の個別処理ごとなので、総時間は保証されない。
    daemon スレッドで実行し、期限に達したら待たずに制御を返す。
    """
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["response"] = httpx.post(endpoint, json=payload, timeout=timeout)
        except BaseException as exc:  # noqa: BLE001 - 呼び出し側スレッドで再送出する
            result["error"] = exc

    worker = threading.Thread(target=run, name="telegram-send", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise httpx.TimeoutException("total deadline exceeded")
    if "error" in result:
        raise result["error"]
    return result["response"]


def _send_message(text: str, kind: str = "unknown") -> bool:
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        logger.warning("Telegram notification skipped: sender is not configured")
        return False

    endpoint = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    last_reason = "unknown"
    attempts = 0
    deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_reason = last_reason if attempts else "DeadlineExceeded"
            break
        attempts = attempt
        wait = BACKOFF_SECONDS * (2 ** (attempt - 1))
        try:
            response = _post_with_deadline(
                endpoint,
                {"chat_id": settings.telegram_chat_id, "text": text},
                min(REQUEST_TIMEOUT_SECONDS, remaining),
            )
            response.raise_for_status()
            if attempt > 1:
                logger.info("Telegram notification sent (kind=%s, attempt=%d)", kind, attempt)
            return True
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            last_reason = f"HTTP {status}"
            retryable = status == 429 or status >= 500
            if status == 429:
                retry_after = _retry_after_seconds(exc.response)
                if retry_after is not None:
                    wait = min(retry_after, RETRY_AFTER_MAX_SECONDS)
        except httpx.TransportError as exc:
            last_reason = type(exc).__name__
            retryable = True
        except Exception as exc:
            # 想定外の例外は再試行しない。token/chat id と本文は出さず例外クラス名のみ。
            last_reason = type(exc).__name__
            retryable = False

        # token/chat id and response body are intentionally not logged.
        logger.warning(
            "Telegram notification attempt failed (kind=%s, attempt=%d/%d, reason=%s)",
            kind, attempt, MAX_ATTEMPTS, last_reason,
        )
        if not retryable:
            break
        if attempt < MAX_ATTEMPTS:
            # 期限を超えて待たない（超える場合は残り時間で打ち切り、次ループで終了）
            time.sleep(max(0.0, min(wait, deadline - time.monotonic())))

    logger.warning(
        "Telegram notification failed (kind=%s, attempts=%d, reason=%s)",
        kind, attempts, last_reason,
    )
    return False


def notify_success(*, title: str, episode_id: int, seq: int, public_url: str | None = None) -> bool:
    """Send one successful-generation notification."""
    settings = get_settings()
    url = public_url or f"{settings.public_base_url.rstrip('/')}/episodes/{episode_id}"
    text = f"✅ Mynews-Radio 番組生成完了\nタイトル: {title}\nエピソード番号: {seq}\n公開URL: {url}"
    return _send_message(text, kind="success")


def notify_failure(*, episode_id: int, phase: str, error: Any) -> bool:
    """Send one failed-generation notification with a sanitized error summary."""
    text = (
        "❌ Mynews-Radio 番組生成失敗\n"
        f"エピソード番号: {episode_id}\n"
        f"失敗工程: {sanitize_error(phase)}\n"
        f"エラー概要: {sanitize_error(error)}"
    )
    return _send_message(text, kind="failure")


def notify_review_needed(*, episode_id: int) -> bool:
    """台本確認待ちを管理画面へのリンク付きで通知する。"""
    settings = get_settings()
    url = f"{settings.public_base_url.rstrip('/')}/admin/episodes/{episode_id}/review"
    return _send_message(
        f"📝 Mynews-Radio 台本の確認待ち\nエピソード番号: {episode_id}\n確認画面: {url}",
        kind="review_needed",
    )
