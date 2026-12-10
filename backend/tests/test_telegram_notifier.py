from contextlib import contextmanager
from unittest.mock import Mock, patch

import httpx
import pytest
from time import sleep as _REAL_SLEEP  # notifier fixture が time.sleep を差し替えるため退避


def test_success_message_contains_required_fields(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token-not-logged")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat-id")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services import telegram_notifier

    response = Mock()
    with patch.object(telegram_notifier, "_http_post", return_value=response) as post:
        assert telegram_notifier.notify_success(title="テックニュース 2099-01-01 #2", episode_id=42, seq=2)
    response.raise_for_status.assert_called_once_with()
    body = post.call_args.kwargs["json"]
    assert "テックニュース 2099-01-01 #2" in body["text"]
    assert "エピソード番号: 2" in body["text"]
    assert "https://radio.beeworks.cc/episodes/42" in body["text"]


def test_failure_message_redacts_secrets_and_truncates(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat-id")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services import telegram_notifier

    response = Mock()
    with patch.object(telegram_notifier, "_http_post", return_value=response) as post:
        assert telegram_notifier.notify_failure(
            episode_id=7,
            phase="synthesize",
            error="api_key=super-secret " + "x" * 500,
        )
    text = post.call_args.kwargs["json"]["text"]
    assert "super-secret" not in text
    assert len(text) < 400
    assert "失敗工程: synthesize" in text


def test_notification_failure_is_best_effort(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services import telegram_notifier

    with patch.object(telegram_notifier, "_http_post", side_effect=RuntimeError("secret")):
        assert telegram_notifier.notify_failure(episode_id=1, phase="build", error="safe") is False


def test_pipeline_failure_notifies_once_and_keeps_failed_status(monkeypatch):
    from app.batch import radio_pipeline
    from app.services.episode_service import EpisodeService

    episode_id = EpisodeService().create_episode("2099-01-01", status="generating", type="radio")
    failure = Mock(side_effect=RuntimeError("notification unavailable"))
    monkeypatch.setattr(radio_pipeline, "import_articles_by_source", Mock(side_effect=RuntimeError("secret")))
    monkeypatch.setattr(radio_pipeline, "notify_failure", failure)

    assert radio_pipeline.run_radio_pipeline(episode_id, episode_date="2099-01-01") is None
    assert failure.call_count == 1
    assert EpisodeService().get_episode(episode_id)["status"] == "failed"


def test_pipeline_notifies_when_new_articles_have_no_summaries(monkeypatch, tmp_path, caplog):
    from app.batch import radio_pipeline
    from app.batch.radio_pipeline import PipelineResult
    from app.services.article_service import ArticleService
    from app.services.episode_service import EpisodeService

    episode_id = EpisodeService().create_episode("2099-01-03", status="generating", type="radio")
    failure = Mock()
    monkeypatch.setattr(radio_pipeline, "import_articles_by_source", Mock(return_value=(1, 0)))
    monkeypatch.setattr(radio_pipeline, "summarize_articles", Mock(return_value=0))
    monkeypatch.setattr(radio_pipeline, "generate_script", Mock(return_value=0))
    monkeypatch.setattr(radio_pipeline, "notify_failure", failure)
    monkeypatch.setattr(ArticleService, "fetch_summaries_for_script", Mock(return_value=[]))

    with caplog.at_level("WARNING"):
        result = radio_pipeline.run_radio_pipeline(
            episode_id,
            episode_date="2099-01-03",
            default_episodes_dir=str(tmp_path),
        )

    assert result is PipelineResult.NO_CONTENT
    failure.assert_called_once_with(
        episode_id=episode_id,
        phase="summarize",
        error="新規記事の要約に成功しませんでした",
    )
    assert "新規記事の要約成功件数が0件" in caplog.text
    assert "No new articles to summarize" not in caplog.text
    assert EpisodeService().get_episode(episode_id) is None


def test_pipeline_does_not_notify_when_no_new_articles_were_imported(monkeypatch, tmp_path):
    from app.batch import radio_pipeline
    from app.batch.radio_pipeline import PipelineResult
    from app.services.article_service import ArticleService
    from app.services.episode_service import EpisodeService

    episode_id = EpisodeService().create_episode("2099-01-04", status="generating", type="radio")
    failure = Mock()
    monkeypatch.setattr(radio_pipeline, "import_articles_by_source", Mock(return_value=(0, 1)))
    monkeypatch.setattr(radio_pipeline, "summarize_articles", Mock(return_value=0))
    monkeypatch.setattr(radio_pipeline, "generate_script", Mock(return_value=0))
    monkeypatch.setattr(radio_pipeline, "notify_failure", failure)
    monkeypatch.setattr(ArticleService, "fetch_summaries_for_script", Mock(return_value=[]))

    result = radio_pipeline.run_radio_pipeline(
        episode_id,
        episode_date="2099-01-04",
        default_episodes_dir=str(tmp_path),
    )

    assert result is PipelineResult.NO_CONTENT
    failure.assert_not_called()
    assert EpisodeService().get_episode(episode_id) is None


@pytest.mark.parametrize("followup_failure", ["script_revision", "final_validation"])
def test_pipeline_suppresses_followup_failure_notification_after_summary_failure(
    monkeypatch, tmp_path, followup_failure
):
    from app.batch import radio_pipeline
    from app.db.connection import get_db_connection as real_get_db_connection
    from app.services.article_service import ArticleService
    from app.services.episode_service import EpisodeService

    service = EpisodeService()
    episode_id = service.create_episode("2099-01-05", status="generating", type="radio")
    with real_get_db_connection() as conn:
        conn.execute("UPDATE episodes SET review_mode='auto' WHERE id=?", (episode_id,))

    def write_script(path, **_kwargs):
        from pathlib import Path

        script_path = Path(path)
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text('{"style":"solo","lines":[{"text":"台本"}]}', encoding="utf-8")
        return 1

    if followup_failure == "script_revision":
        @contextmanager
        def fail_revision_insert():
            with real_get_db_connection() as conn:
                class ConnectionProxy:
                    def execute(self, sql, params=()):
                        if sql.lstrip().upper().startswith("INSERT INTO SCRIPT_REVISIONS"):
                            raise RuntimeError("simulated revision persistence failure")
                        return conn.execute(sql, params)

                yield ConnectionProxy()

        monkeypatch.setattr(radio_pipeline, "get_db_connection", fail_revision_insert)

    failure = Mock()
    monkeypatch.setattr(radio_pipeline, "notify_failure", failure)
    monkeypatch.setattr(radio_pipeline, "import_articles_by_source", Mock(return_value=(1, 0)))
    monkeypatch.setattr(radio_pipeline, "summarize_articles", Mock(return_value=0))
    monkeypatch.setattr(
        ArticleService,
        "fetch_summaries_for_script",
        Mock(return_value=[{"id": 1, "article_id": 1, "title": "既存記事", "summary": "既存要約", "importance_score": 5}]),
    )
    monkeypatch.setattr(radio_pipeline, "generate_script", write_script)
    monkeypatch.setattr(radio_pipeline, "override_script_title", Mock())
    monkeypatch.setattr(radio_pipeline, "review_script", Mock(return_value={"revised": False, "review_count": 0}))
    monkeypatch.setattr(radio_pipeline, "should_run_final_validation", Mock(return_value=True))
    monkeypatch.setattr(
        radio_pipeline,
        "validate_final_script_file",
        Mock(return_value={"can_synthesize": False, "critical_issues": [{"message": "検証失敗"}], "warnings": []}),
    )

    result = radio_pipeline.run_radio_pipeline(
        episode_id,
        episode_date="2099-01-05",
        default_episodes_dir=str(tmp_path),
    )

    assert result is None
    failure.assert_called_once_with(
        episode_id=episode_id,
        phase="summarize",
        error="新規記事の要約に成功しませんでした",
    )
    assert service.get_episode(episode_id)["status"] == "failed"


def test_radio_pipeline_success_keeps_completed_when_notification_raises(monkeypatch, tmp_path):
    from app.batch import radio_pipeline
    from app.services.episode_service import EpisodeService

    episode_id = EpisodeService().create_episode("2099-01-02", status="generating", type="radio")
    episode_dir = tmp_path / str(episode_id)
    success = Mock(side_effect=RuntimeError("notification unavailable"))

    def write_script(path, **_kwargs):
        path_obj = __import__("pathlib").Path(path)
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        path_obj.write_text('{"title":"テスト番組","lines":[{"text":"hello"}]}', encoding="utf-8")
        return 1

    monkeypatch.setattr(radio_pipeline, "notify_success", success)
    monkeypatch.setattr(radio_pipeline, "import_articles_by_source", Mock(return_value=(1, 0)))
    monkeypatch.setattr(radio_pipeline, "summarize_articles", Mock(return_value=1))
    monkeypatch.setattr(radio_pipeline, "generate_script", write_script)
    monkeypatch.setattr(radio_pipeline, "override_script_title", Mock())
    monkeypatch.setattr(radio_pipeline, "review_script", Mock(return_value={"revised": False, "review_count": 0}))
    monkeypatch.setattr(radio_pipeline, "select_episode_categories", Mock(return_value=[]))
    monkeypatch.setattr(radio_pipeline, "synthesize_episode", Mock(return_value=1))
    monkeypatch.setattr(radio_pipeline, "build_episode", Mock(return_value={"title": "テスト番組", "audio_path": "episode.mp3"}))

    result = radio_pipeline.run_radio_pipeline(
        episode_id, episode_date="2099-01-02", default_episodes_dir=str(tmp_path)
    )
    assert result["title"] == "テスト番組"
    assert success.call_count == 1
    assert EpisodeService().get_episode(episode_id)["status"] == "completed"


def test_orchestrate_success_keeps_completed_when_notification_raises(monkeypatch, tmp_path):
    from app.batch import orchestrate
    from app.services.episode_service import EpisodeService

    monkeypatch.setattr(orchestrate, "EPISODES_DIR", str(tmp_path))
    success = Mock(side_effect=RuntimeError("notification unavailable"))
    monkeypatch.setattr(orchestrate, "notify_success", success)
    monkeypatch.setattr(orchestrate, "import_articles_by_source", Mock(return_value=(1, 0)))
    monkeypatch.setattr(orchestrate, "summarize_articles", Mock(return_value=1))
    def write_script(path, **_kwargs):
        from pathlib import Path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text('{"style":"solo","lines":[{"text":"生成台本"}]}', encoding="utf-8")
        return 1
    monkeypatch.setattr(orchestrate, "generate_script", write_script)
    monkeypatch.setattr(orchestrate, "override_script_title", Mock())
    monkeypatch.setattr(orchestrate, "review_script", Mock(return_value={"revised": False, "review_count": 0}))
    monkeypatch.setattr(orchestrate, "synthesize_episode", Mock(return_value=1))
    monkeypatch.setattr(orchestrate, "build_episode", Mock(return_value={"duration_seconds": 1}))
    monkeypatch.setattr(orchestrate, "_update_episode_audio", Mock())

    orchestrate.run("2099-01-03")
    episode = EpisodeService().get_episode_list()[0]
    assert success.call_count == 1
    assert episode["status"] == "completed"


def test_orchestrate_failure_keeps_failed_when_notification_raises(monkeypatch, tmp_path):
    from app.batch import orchestrate
    from app.services.episode_service import EpisodeService

    monkeypatch.setattr(orchestrate, "EPISODES_DIR", str(tmp_path))
    failure = Mock(side_effect=RuntimeError("notification unavailable"))
    monkeypatch.setattr(orchestrate, "notify_failure", failure)
    monkeypatch.setattr(orchestrate, "import_articles_by_source", Mock(side_effect=RuntimeError("step failed")))

    try:
        orchestrate.run("2099-01-04")
    except RuntimeError as exc:
        assert str(exc) == "step failed"
    else:
        raise AssertionError("orchestrate.run should propagate the generation failure")
    episode = EpisodeService().get_episode_list()[0]
    assert failure.call_count == 1
    assert episode["status"] == "failed"


# ---------------------------------------------------------------------------
# retry / backoff
# ---------------------------------------------------------------------------

TOKEN = "123456:SECRET-token-value-not-logged"
CHAT_ID = "-100987654321"


@pytest.fixture
def notifier(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT_ID)
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services import telegram_notifier

    sleeps = []
    monkeypatch.setattr(telegram_notifier.time, "sleep", sleeps.append)
    return telegram_notifier


def _resp(status, body=None):
    request = httpx.Request("POST", "https://api.telegram.org/botX/sendMessage")
    return httpx.Response(status, json=body or {"ok": status == 200, "description": "BODY-SECRET"}, request=request)


@pytest.mark.parametrize(
    "first",
    [
        _resp(500),
        _resp(503),
        _resp(429, {"ok": False, "parameters": {"retry_after": 1}}),
        httpx.ReadTimeout("timeout"),
        httpx.ConnectError("conn"),
    ],
)
def test_retry_then_success(notifier, first):
    with patch.object(notifier, "_http_post", side_effect=[first, _resp(200)]) as post:
        assert notifier.notify_review_needed(episode_id=1) is True
    assert post.call_count == 2


def test_all_attempts_transient_failure_returns_false(notifier, caplog):
    with patch.object(notifier, "_http_post", side_effect=[_resp(500)] * 10) as post:
        with caplog.at_level("WARNING"):
            assert notifier.notify_review_needed(episode_id=1) is False
    assert post.call_count == notifier.MAX_ATTEMPTS
    final = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Telegram notification failed (")]
    assert len(final) == 1
    assert "kind=review_needed" in final[0]
    assert f"attempts={notifier.MAX_ATTEMPTS}" in final[0]
    assert "HTTP 500" in final[0]


def test_exponential_backoff_waits(notifier, monkeypatch):
    sleeps = []
    monkeypatch.setattr(notifier.time, "sleep", sleeps.append)
    with patch.object(notifier, "_http_post", side_effect=httpx.ConnectError("x")):
        assert notifier.notify_success(title="t", episode_id=1, seq=1) is False
    assert sleeps == [notifier.BACKOFF_SECONDS, notifier.BACKOFF_SECONDS * 2]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retried(notifier, status, caplog):
    with patch.object(notifier, "_http_post", return_value=_resp(status)) as post:
        with caplog.at_level("WARNING"):
            assert notifier.notify_failure(episode_id=1, phase="p", error="e") is False
    assert post.call_count == 1
    assert "kind=failure" in caplog.text and "attempts=1" in caplog.text


def test_429_retry_after_is_used_and_capped(notifier, monkeypatch):
    sleeps = []
    monkeypatch.setattr(notifier.time, "sleep", sleeps.append)
    responses = [
        _resp(429, {"ok": False, "parameters": {"retry_after": 2}}),
        _resp(429, {"ok": False, "parameters": {"retry_after": 999}}),
        _resp(200),
    ]
    with patch.object(notifier, "_http_post", side_effect=responses):
        assert notifier.notify_review_needed(episode_id=1) is True
    assert sleeps == [2.0, notifier.RETRY_AFTER_MAX_SECONDS]


def test_total_deadline_is_bounded(notifier):
    assert notifier.TOTAL_DEADLINE_SECONDS <= 40


class _StallServer:
    """指定の挙動で応答を引き延ばすローカルTCPサーバー。切断(EOF)を観測する。"""

    def __init__(self, behavior):
        import socket
        import threading

        self.behavior = behavior  # "silent" | "drip" | "401_stall"
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.eofs = []  # 接続ごとの EOF 観測 Event
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    @property
    def accepted(self):
        with self.lock:
            return len(self.eofs)

    def _serve(self):
        import socket
        import threading

        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            eof = threading.Event()
            with self.lock:
                self.eofs.append(eof)
            threading.Thread(target=self._handle, args=(conn, eof), daemon=True).start()

    def _handle(self, conn, eof):
        import time as real_time

        conn.settimeout(0.05)
        sent_head = False
        if self.behavior == "gzip429_then_200":
            try:
                conn.settimeout(2.0)
                conn.recv(65536)  # リクエストを読み捨てる
                with self.lock:
                    index = len(self.eofs) - 1
                if index == 0:
                    body = b"\x00broken-gzip-body"
                    conn.sendall(
                        b"HTTP/1.1 429 Too Many Requests\r\nContent-Encoding: gzip\r\n"
                        b"Content-Type: application/json\r\nContent-Length: %d\r\n"
                        b"Connection: close\r\n\r\n" % len(body) + body
                    )
                else:
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 2\r\nConnection: close\r\n\r\n{}"
                    )
            except OSError:
                pass
            finally:
                conn.close()
                eof.set()
            return
        try:
            while not self.stop.is_set():
                try:
                    if conn.recv(4096) == b"":
                        return
                except OSError as exc:
                    if not isinstance(exc, TimeoutError):
                        return
                if self.behavior == "drip":
                    conn.sendall(b"X-Drip: 1\r\n" if sent_head else b"HTTP/1.1 200 OK\r\n")
                    sent_head = True
                elif self.behavior == "401_stall" and not sent_head:
                    conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 100\r\n\r\n")
                    sent_head = True
                _REAL_SLEEP(0.05)
        except OSError:
            pass
        finally:
            conn.close()
            eof.set()

    def close(self):
        self.stop.set()
        self.sock.close()


@pytest.fixture
def stall_server(notifier, monkeypatch):
    import time as real_time

    servers = []

    def make(behavior, deadline):
        server = _StallServer(behavior)
        servers.append(server)
        monkeypatch.setattr(notifier, "API_BASE", server.base)
        monkeypatch.setattr(notifier, "TOTAL_DEADLINE_SECONDS", deadline)
        monkeypatch.setattr(notifier, "REQUEST_TIMEOUT_SECONDS", 10.0)
        monkeypatch.setattr(notifier, "BACKOFF_SECONDS", 0.05)
        monkeypatch.setattr(notifier.time, "sleep", _REAL_SLEEP)
        return server

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield make
    for server in servers:
        server.close()


@pytest.mark.parametrize("behavior", ["silent", "drip"])
def test_slow_transport_returns_at_deadline_and_closes_connections(notifier, stall_server, behavior):
    import time as real_time

    server = stall_server(behavior, 1.5)
    started = real_time.monotonic()
    assert notifier.notify_review_needed(episode_id=1) is False
    elapsed = real_time.monotonic() - started
    assert elapsed < 1.5 + 0.5
    assert server.accepted >= 1
    # 戻った時点でクライアントは接続を閉じている（サーバー側でEOFを観測）
    for eof in list(server.eofs):
        assert eof.wait(2.0)


def test_name_resolution_respects_deadline_and_no_post_after_it(notifier, stall_server, monkeypatch):
    import socket
    import time as real_time

    server = stall_server("silent", 0.3)
    monkeypatch.setattr(notifier, "API_BASE", "http://slow-dns.invalid:80")

    def slow_getaddrinfo(*_a, **_k):
        _REAL_SLEEP(1.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", server.sock.getsockname()[1]))]

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    started = real_time.monotonic()
    assert notifier.notify_review_needed(episode_id=1) is False
    assert real_time.monotonic() - started < 0.3 + 0.3
    _REAL_SLEEP(1.2)  # 解決スレッドが完了しても POST は始まらない
    assert server.accepted == 0


def test_env_proxy_is_used_and_deadline_applies(notifier, stall_server, monkeypatch):
    import time as real_time

    proxy = stall_server("silent", 1.0)
    monkeypatch.setattr(notifier, "API_BASE", "http://telegram.invalid:80")
    monkeypatch.setenv("HTTP_PROXY", proxy.base)
    started = real_time.monotonic()
    assert notifier.notify_review_needed(episode_id=1) is False
    assert real_time.monotonic() - started < 1.0 + 0.5
    assert proxy.accepted >= 1  # 直接ではなくプロキシへ接続した


def test_no_proxy_bypasses_proxy(notifier, stall_server, monkeypatch):
    target = stall_server("silent", 0.5)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # 到達不能
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert notifier.notify_review_needed(episode_id=1) is False
    assert target.accepted >= 1


def test_429_with_undecodable_gzip_body_retries_through_real_transport(notifier, stall_server, monkeypatch):
    server = stall_server("gzip429_then_200", 10.0)
    monkeypatch.setattr(notifier, "BACKOFF_SECONDS", 0.05)
    assert notifier.notify_review_needed(episode_id=1) is True
    assert server.accepted == 2


def test_proxy_selection_matches_httpx_rules(monkeypatch):
    from app.services import telegram_notifier as n

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    url = "https://api.telegram.org/botX/sendMessage"

    assert n._env_proxy_for(url) is None
    monkeypatch.setenv("ALL_PROXY", "http://all-proxy:3128")
    assert n._env_proxy_for(url) == "http://all-proxy:3128"
    monkeypatch.setenv("HTTPS_PROXY", "http://https-proxy:3128")
    assert n._env_proxy_for(url) == "http://https-proxy:3128"  # スキーム別が優先
    monkeypatch.setenv("NO_PROXY", "https://api.telegram.org")  # URL形式
    assert n._env_proxy_for(url) is None
    monkeypatch.setenv("NO_PROXY", "telegram.org")  # サフィックス一致
    assert n._env_proxy_for(url) is None
    monkeypatch.setenv("NO_PROXY", ".telegram.org")
    assert n._env_proxy_for(url) is None
    monkeypatch.setenv("NO_PROXY", "example.com")
    assert n._env_proxy_for(url) == "http://https-proxy:3128"
    monkeypatch.setenv("NO_PROXY", "*")
    assert n._env_proxy_for(url) is None


def test_ipv6_proxy_reaches_connect_with_brackets_removed(notifier, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://[::1]:8080")
    assert notifier._env_proxy_for("https://api.telegram.org/botX/sendMessage") == "http://[::1]:8080"

    seen = []

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        seen.append((host, port))
        raise notifier.httpcore.ConnectError("blocked in test")

    monkeypatch.setattr(notifier.httpcore.SyncBackend, "connect_tcp", fake_connect)
    monkeypatch.setattr(notifier.time, "sleep", lambda s: None)
    assert notifier.notify_review_needed(episode_id=1) is False
    assert seen and all(entry == ("::1", 8080) for entry in seen)


def test_idn_proxy_host_and_percent_auth_match_httpx(notifier, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://us%40er:p%2540ss@プロキシ.example:3128")
    seen = {}

    class FakePool:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            raise notifier.httpcore.ConnectError("stop")

    monkeypatch.setattr(notifier.httpcore, "HTTPProxy", FakePool)
    monkeypatch.setattr(notifier.time, "sleep", lambda s: None)
    assert notifier.notify_review_needed(episode_id=1) is False
    expected = httpx.Proxy("http://us%40er:p%2540ss@プロキシ.example:3128")
    assert seen["proxy_url"].host == expected.url.raw_host  # punycode のまま
    assert seen["proxy_url"].host == b"xn--" + seen["proxy_url"].host[4:]
    assert seen["proxy_auth"] == ("us@er", "p%40ss")  # 一度だけデコード


def test_keyboard_interrupt_during_resolver_start_propagates_and_returns_slot(notifier, monkeypatch):
    import threading

    monkeypatch.setattr(notifier, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(notifier, "API_BASE", "http://interrupt.invalid:80")
    original_start = threading.Thread.start

    def interrupting_start(self):
        if self.name == "telegram-resolve":
            raise KeyboardInterrupt
        return original_start(self)

    monkeypatch.setattr(threading.Thread, "start", interrupting_start)
    with pytest.raises(KeyboardInterrupt):
        notifier._send_message("x", kind="success")
    monkeypatch.setattr(threading.Thread, "start", original_start)
    assert notifier._RESOLVER_SLOTS.acquire(blocking=False)  # 中断でも枠は戻る


def test_proxy_auth_with_empty_username_matches_httpx(notifier, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://:secret@proxy.invalid:8080")
    seen = {}

    class FakePool:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            raise notifier.httpcore.ConnectError("stop")

    monkeypatch.setattr(notifier.httpcore, "HTTPProxy", FakePool)
    monkeypatch.setattr(notifier.time, "sleep", lambda s: None)
    assert notifier.notify_review_needed(episode_id=1) is False
    assert seen["proxy_auth"] == httpx.Proxy("http://:secret@proxy.invalid:8080").auth == ("", "secret")


def test_interrupt_after_worker_started_keeps_slot_until_worker_finishes(notifier, monkeypatch):
    import socket
    import threading

    monkeypatch.setattr(notifier, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(notifier, "API_BASE", "http://started.invalid:80")
    release_dns = threading.Event()
    entered = threading.Event()

    def blocking_getaddrinfo(*_a, **_k):
        entered.set()
        release_dns.wait(5)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", blocking_getaddrinfo)
    original_start = threading.Thread.start
    errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    def start_then_interrupt(self):
        original_start(self)
        if self.name == "telegram-resolve":
            assert entered.wait(2)  # ワーカーが名前解決中の状態で割り込む
            raise KeyboardInterrupt

    monkeypatch.setattr(threading.Thread, "start", start_then_interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            notifier._send_message("x", kind="success")
        # 実行中のワーカーが枠を保持している
        assert not notifier._RESOLVER_SLOTS.acquire(blocking=False)
    finally:
        release_dns.set()
        monkeypatch.setattr(threading.Thread, "start", original_start)
    assert notifier._RESOLVER_SLOTS.acquire(timeout=2)  # 終了後に一度だけ返る
    notifier._RESOLVER_SLOTS.release()
    assert errors == []  # 二重返却(ValueError)なし


def test_resolver_thread_start_failure_returns_slot(notifier, monkeypatch):
    import threading

    monkeypatch.setattr(notifier, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(notifier, "API_BASE", "http://start-fail.invalid:80")
    monkeypatch.setattr(notifier.time, "sleep", lambda s: None)
    original_start = threading.Thread.start

    def failing_start(self):
        if self.name == "telegram-resolve":
            raise RuntimeError("can't start new thread")
        return original_start(self)

    monkeypatch.setattr(threading.Thread, "start", failing_start)
    assert notifier.notify_review_needed(episode_id=1) is False
    monkeypatch.setattr(threading.Thread, "start", original_start)
    # 枠が戻っているので、次の通知で名前解決に進める
    assert notifier._RESOLVER_SLOTS.acquire(blocking=False)
    notifier._RESOLVER_SLOTS.release()


def test_resolver_slots_exhausted_still_honors_deadline(notifier, monkeypatch):
    import socket
    import threading
    import time as real_time

    monkeypatch.setattr(notifier, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1))
    notifier._RESOLVER_SLOTS.acquire()  # 空きなし
    monkeypatch.setattr(notifier, "TOTAL_DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(notifier, "API_BASE", "http://slot-test.invalid:80")
    monkeypatch.setattr(notifier.time, "sleep", _REAL_SLEEP)
    called = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: called.append(1) or [])
    started = real_time.monotonic()
    assert notifier.notify_review_needed(episode_id=1) is False
    assert real_time.monotonic() - started < 0.3 + 0.3
    assert called == []


def test_4xx_is_final_even_if_body_stalls(notifier, stall_server):
    server = stall_server("401_stall", 5.0)
    assert notifier.notify_failure(episode_id=1, phase="p", error="e") is False
    assert server.accepted == 1
    assert server.eofs[0].wait(2.0)


def test_log_mask_only_applies_to_telegram_urls(notifier, caplog):
    def real_client_post(url, json=None, budget=None):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        with httpx.Client(transport=transport) as client:
            client.get("https://example.com/bots/health")
            client.get("https://other.example.com/botfoo/x")
            return client.post(url, json=json)

    with patch.object(notifier, "_http_post", side_effect=real_client_post):
        with caplog.at_level("DEBUG", logger="httpx"):
            notifier.notify_review_needed(episode_id=1)
    assert "https://example.com/bots/health" in caplog.text
    assert "https://other.example.com/botfoo/x" in caplog.text
    assert TOKEN not in caplog.text


def test_httpx_request_log_masks_bot_token(notifier, caplog):
    def real_client_post(url, json=None, budget=None):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        with httpx.Client(transport=transport) as client:
            return client.post(url, json=json)

    with patch.object(notifier, "_http_post", side_effect=real_client_post):
        with caplog.at_level("DEBUG", logger="httpx"):
            assert notifier.notify_review_needed(episode_id=1) is True
    assert any("HTTP Request" in r.getMessage() for r in caplog.records)
    assert TOKEN not in caplog.text and "SECRET-token-value" not in caplog.text
    assert "https://api.telegram.org/bot[REDACTED]/sendMessage" in caplog.text


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "-1", '"abc"', "true"])
def test_invalid_retry_after_falls_back_to_backoff(notifier, monkeypatch, bad):
    sleeps = []
    monkeypatch.setattr(notifier.time, "sleep", sleeps.append)
    body = '{"ok": false, "parameters": {"retry_after": %s}}' % bad
    request = httpx.Request("POST", "https://api.telegram.org/botX/sendMessage")
    bad_resp = httpx.Response(429, content=body.encode(), request=request)
    with patch.object(notifier, "_http_post", side_effect=[bad_resp, _resp(200)]):
        assert notifier.notify_review_needed(episode_id=1) is True
    assert sleeps == [notifier.BACKOFF_SECONDS]


def test_unconfigured_sender_skips_without_request(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services import telegram_notifier

    with patch.object(telegram_notifier, "_http_post") as post:
        assert telegram_notifier.notify_review_needed(episode_id=1) is False
    post.assert_not_called()


def test_logs_never_contain_secrets(notifier, caplog):
    errors = [
        httpx.ConnectError(f"failed https://api.telegram.org/bot{TOKEN}/sendMessage chat {CHAT_ID}"),
        _resp(500),
        _resp(429, {"ok": False, "description": "BODY-SECRET", "parameters": {"retry_after": 1}}),
    ]
    with patch.object(notifier, "_http_post", side_effect=errors):
        with caplog.at_level("DEBUG"):
            assert notifier.notify_review_needed(episode_id=1) is False
    assert caplog.records
    for secret in (TOKEN, "SECRET-token-value", CHAT_ID, "BODY-SECRET"):
        assert secret not in caplog.text
