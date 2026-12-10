"""Telegram generation notifications.

通知は生成処理の結果を変更しない best-effort の副作用として扱う。
Bot token は設定からのみ読み込み、本文・ログ・例外へ含めない。
"""

import json as _json
import logging
import math
import re
import socket
import threading
import time
import urllib.request
from urllib.parse import urlsplit
from typing import Any

import httpcore
import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

_MAX_ERROR_LENGTH = 240
# 有限リトライ設定。HTTP I/O（接続・TLS・ヘッダー・本文）とバックオフを含む実時間の期限。
# 各ソケット操作の timeout を残り時間で切り詰めるため、期限を超えて待たない
# （DNS 解決のみ OS 依存で中断できない）。
TOTAL_DEADLINE_SECONDS = 40.0
API_BASE = "https://api.telegram.org"
_MAX_RESPONSE_BYTES = 65536
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0  # 1s -> 2s の指数バックオフ
RETRY_AFTER_MAX_SECONDS = 5.0  # 429 の retry_after はこの秒数で切り詰める
REQUEST_TIMEOUT_SECONDS = 10.0
_BOT_URL_PATTERN = re.compile(r"(https://api\.telegram\.org/bot)[^/\s\"']+(/)")


class _RedactBotTokenFilter(logging.Filter):
    """httpx の INFO リクエストログに含まれる Bot token 入り URL をマスクする。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if "api.telegram.org/bot" in message:
            record.msg = _BOT_URL_PATTERN.sub(r"\1[REDACTED]\2", message)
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


class _DeadlineStream(httpcore.NetworkStream):
    """各ソケット操作の timeout を、試行期限までの残り時間で切り詰める。"""

    def __init__(self, inner: httpcore.NetworkStream, deadline: float) -> None:
        self._inner = inner
        self._deadline = deadline

    def _remaining(self, timeout: float | None, exc: type[Exception]) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise exc("attempt deadline exceeded")
        return remaining if timeout is None else min(timeout, remaining)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._remaining(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._remaining(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        inner = self._inner.start_tls(
            ssl_context, server_hostname, self._remaining(timeout, httpcore.ConnectTimeout)
        )
        return _DeadlineStream(inner, self._deadline)

    def get_extra_info(self, info: str):
        return self._inner.get_extra_info(info)


# 期限後も残りうる名前解決スレッドの同時実行数を制限する。
_RESOLVER_SLOTS = threading.BoundedSemaphore(4)


def _resolve_with_deadline(host: str, port: int, deadline: float) -> list[str]:
    """名前解決を期限内で終える。期限超過時は待たずに ConnectTimeout。

    getaddrinfo は中断できないため daemon スレッドで実行する（POST はまだ始まっていない）。
    """
    try:
        socket.inet_pton(socket.AF_INET, host)
        return [host]
    except OSError:
        pass
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return [host]
    except OSError:
        pass

    result: dict[str, Any] = {}

    # スロットの返却責任は「ワーカーが動き出したらワーカー、起動に失敗したら呼び出し側」の
    # どちらか一方だけに決める（二重返却・実行中の早期返却を防ぐ）。
    ownership_lock = threading.Lock()
    owner: dict[str, str | None] = {"who": None}

    def run() -> None:
        with ownership_lock:
            if owner["who"] == "caller":  # 呼び出し側が既に枠を返した
                return
            owner["who"] = "worker"
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result["ips"] = list(dict.fromkeys(info[4][0] for info in infos))
        except OSError as exc:
            result["error"] = exc
        finally:
            _RESOLVER_SLOTS.release()

    remaining = deadline - time.monotonic()
    # 空きスロットが無ければ期限まで待ち、取れなければ ConnectTimeout（期限は守る）
    if remaining <= 0 or not _RESOLVER_SLOTS.acquire(timeout=remaining):
        raise httpcore.ConnectTimeout("no resolver slot before attempt deadline")
    remaining = max(deadline - time.monotonic(), 0.0)
    worker = threading.Thread(target=run, name="telegram-resolve", daemon=True)
    try:
        worker.start()
    except BaseException as exc:
        with ownership_lock:
            if owner["who"] is None:  # ワーカー未起動のときだけ呼び出し側が返す
                owner["who"] = "caller"
                _RESOLVER_SLOTS.release()
        if isinstance(exc, Exception):
            raise httpcore.ConnectError("could not start resolver thread") from None
        raise  # KeyboardInterrupt 等の中断は握りつぶさず伝播させる
    worker.join(remaining)
    if worker.is_alive():
        raise httpcore.ConnectTimeout("name resolution exceeded attempt deadline")
    if "error" in result:
        raise httpcore.ConnectError(f"name resolution failed: {type(result['error']).__name__}")
    return result["ips"]


class _DeadlineBackend(httpcore.NetworkBackend):
    """名前解決と接続候補ごとの接続に、試行期限の残り時間を適用する。"""

    def __init__(self, deadline: float) -> None:
        self._inner = httpcore.SyncBackend()
        self._deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        last_exc: Exception = httpcore.ConnectError("no address candidates")
        for ip in _resolve_with_deadline(host, port, self._deadline):
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise httpcore.ConnectTimeout("attempt deadline exceeded")
            try:
                stream = self._inner.connect_tcp(
                    ip, port, remaining if timeout is None else min(timeout, remaining),
                    local_address, socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
                continue
            return _DeadlineStream(stream, self._deadline)
        raise last_exc

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def _proxy_mount_rules() -> list[tuple[str, str | None]]:
    """httpx（trust_env=True）と同じ規則で環境変数から (パターン, プロキシURL|None) を作る。

    HTTP_PROXY / HTTPS_PROXY / ALL_PROXY と、URL形式・ドメイン・IP・`*` を含む NO_PROXY。
    """
    info = urllib.request.getproxies()
    rules: list[tuple[str, str | None]] = []
    for scheme in ("http", "https", "all"):
        value = info.get(scheme)
        if value:
            rules.append((f"{scheme}://", value if "://" in value else f"http://{value}"))
    for host in (h.strip() for h in info.get("no", "").split(",")):
        if host == "*":
            return []
        if not host:
            continue
        if "://" in host:
            rules.append((host, None))
        elif _is_ip(host, socket.AF_INET):
            rules.append((f"all://{host}", None))
        elif _is_ip(host, socket.AF_INET6):
            rules.append((f"all://[{host}]", None))
        elif host.lower() == "localhost":
            rules.append((f"all://{host}", None))
        else:
            rules.append((f"all://*{host}", None))
    return rules


def _is_ip(value: str, family: int) -> bool:
    try:
        socket.inet_pton(family, value)
        return True
    except OSError:
        return False


def _env_proxy_for(endpoint: str) -> str | None:
    """環境変数に基づくプロキシURL（直接接続なら None）。選択規則は httpx と同じ。"""
    target = httpx.URL(endpoint)
    matched: list[tuple[tuple[int, int, int], str | None]] = []
    for pattern, proxy in _proxy_mount_rules():
        url = httpx.URL(pattern)
        scheme = "" if url.scheme == "all" else url.scheme
        host = "" if url.host == "*" else url.host
        if scheme and scheme != target.scheme:
            continue
        if host:
            if host.startswith("*."):
                regex = rf"^.+\.{re.escape(host[2:])}$"
            elif host.startswith("*"):
                regex = rf"^(.+\.)?{re.escape(host[1:])}$"
            else:
                regex = rf"^{re.escape(host)}$"
            if not re.match(regex, target.host):
                continue
        if url.port is not None and url.port != target.port:
            continue
        priority = (0 if url.port is not None else 1, -len(host), -len(scheme))
        matched.append((priority, proxy))
    if not matched:
        return None
    return min(matched, key=lambda item: item[0])[1]


def _http_post(endpoint: str, *, json: dict, budget: float) -> httpx.Response:
    """1試行を budget 秒（名前解決〜接続〜ヘッダー〜本文）以内に同期で完了させる。

    httpcore の公開API（ConnectionPool / HTTPProxy / NetworkBackend）だけを使う。
    スレッドの POST は行わず、戻った時点で接続は閉じている。ステータスはヘッダー受信時点で
    確定し、本文は 429（retry_after 用）だけ期限とサイズ上限付きで読む。
    HTTP(S)_PROXY / NO_PROXY は従来どおり反映する。
    """
    deadline = time.monotonic() + budget
    parts = urlsplit(endpoint)
    body_bytes = _json.dumps(json, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"Host", parts.netloc.encode()),
        (b"Content-Type", b"application/json"),
        (b"Content-Length", str(len(body_bytes)).encode()),
        (b"Accept-Encoding", b"identity"),
        (b"Connection", b"close"),
    ]
    options: dict[str, Any] = {
        "ssl_context": httpx.create_ssl_context(),
        "network_backend": _DeadlineBackend(deadline),
        "max_connections": 1,
    }
    proxy = _env_proxy_for(endpoint)
    if proxy:
        proxy_url = httpx.URL(proxy)
        # 構造化された入力で渡す（IPv6 リテラルの括弧の再組み立てを避ける）
        proxy_origin = httpcore.URL(
            scheme=proxy_url.scheme.encode(),
            host=proxy_url.raw_host,  # 国際化ドメイン名は ASCII(punycode) のまま
            port=proxy_url.port,
            target=b"/",
        )
        proxy_auth = httpx.Proxy(proxy).auth  # httpx の公開APIが返す（デコード済み）認証情報
        pool_factory = lambda: httpcore.HTTPProxy(  # noqa: E731
            proxy_url=proxy_origin, proxy_auth=proxy_auth, **options
        )
    else:
        pool_factory = lambda: httpcore.ConnectionPool(**options)  # noqa: E731

    timeout = {"connect": budget, "read": budget, "write": budget, "pool": budget}
    try:
        with pool_factory() as pool:
            with pool.stream(
                "POST", endpoint, headers=headers, content=body_bytes,
                extensions={"timeout": timeout},
            ) as response:
                status = response.status
                body = b""
                if status == 429:
                    try:
                        for chunk in response.iter_stream():
                            body += chunk
                            if len(body) > _MAX_RESPONSE_BYTES:
                                body = b""
                                break
                    except httpcore.TimeoutException:
                        body = b""  # 本文が読めなくても 429 の判定は維持する
                    except (httpcore.NetworkError, httpcore.ProtocolError):
                        body = b""
    except httpcore.TimeoutException as exc:
        raise httpx.TimeoutException(f"{type(exc).__name__}") from None
    except (
        httpcore.NetworkError,
        httpcore.ProxyError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
    ) as exc:
        raise httpx.TransportError(f"{type(exc).__name__}") from None
    request = httpx.Request("POST", endpoint)
    return httpx.Response(status, content=body, request=request)


def _send_message(text: str, kind: str = "unknown") -> bool:
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        logger.warning("Telegram notification skipped: sender is not configured")
        return False

    endpoint = f"{API_BASE}/bot{settings.telegram_bot_token}/sendMessage"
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
            response = _http_post(
                endpoint,
                json={"chat_id": settings.telegram_chat_id, "text": text},
                budget=min(REQUEST_TIMEOUT_SECONDS, remaining),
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
