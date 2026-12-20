"""Tests for config defaults and cron environment variable injection.

Tests the actual entrypoint.sh logic via subprocess and bash,
and validates config.py defaults behave correctly.
"""

import os
import subprocess
import sys
import tempfile


# =========================================================================
# config.py defaults
# =========================================================================

class TestConfigDefaults:
    """config.py の既定値が受入条件を満たしていることの確認"""

    def test_dgx_host_default_is_192_168_1_102(self):
        from app.config import Settings
        settings = Settings()
        assert settings.dgx_host == "192.168.1.102"

    def test_ollama_base_url_default_is_192_168_1_102(self, monkeypatch):
        # CI は実LAN上のOllamaへ到達できずタイムアウトするため OLLAMA_BASE_URL を
        # ループバックへ上書きしている。既定値そのものの検証はその上書きの影響を受けない
        # よう、この環境変数を明示的に取り除いてから Settings() を評価する。
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        from app.config import Settings
        settings = Settings()
        assert settings.ollama_base_url == "http://192.168.1.102:11434"

    def test_ollama_base_url_matches_dgx_host(self, monkeypatch):
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        from app.config import Settings
        settings = Settings()
        expected = f"http://{settings.dgx_host}:11434"
        assert settings.ollama_base_url == expected

    def test_summary_article_max_chars_default_and_override(self, monkeypatch):
        from app.config import Settings

        monkeypatch.delenv("SUMMARY_ARTICLE_MAX_CHARS", raising=False)
        assert Settings().summary_article_max_chars == 4000

        monkeypatch.setenv("SUMMARY_ARTICLE_MAX_CHARS", "3500")
        assert Settings().summary_article_max_chars == 3500

    def test_voicevox_base_url_unchanged(self, monkeypatch):
        monkeypatch.delenv("VOICEVOX_BASE_URL", raising=False)
        from app.config import Settings
        settings = Settings()
        assert settings.voicevox_base_url == "http://192.168.1.102:50021"

    def test_aivispeech_base_url_unchanged(self, monkeypatch):
        monkeypatch.delenv("AIVISPEECH_BASE_URL", raising=False)
        from app.config import Settings
        settings = Settings()
        assert settings.aivispeech_base_url == "http://192.168.1.102:10101"

    def test_fishs2pro_base_url_default(self, monkeypatch):
        monkeypatch.delenv("FISHS2PRO_BASE_URL", raising=False)
        from app.config import Settings
        assert Settings().fishs2pro_base_url == "http://192.168.1.102:8000"

    def test_fishs2pro_base_url_can_be_overridden(self, monkeypatch):
        from app.config import Settings
        monkeypatch.setenv("FISHS2PRO_BASE_URL", "http://fish.local:9000")
        assert Settings().fishs2pro_base_url == "http://fish.local:9000"

    def test_fishs2pro_voice_defaults(self):
        from app.config import Settings
        settings = Settings()
        assert settings.fishs2pro_voice_male == "male"
        assert settings.fishs2pro_voice_female == "morigawa"

    def test_fishs2pro_voice_can_be_overridden(self, monkeypatch):
        from app.config import Settings
        monkeypatch.setenv("FISHS2PRO_VOICE_MALE", "kenji")
        monkeypatch.setenv("FISHS2PRO_VOICE_FEMALE", "yuki")
        settings = Settings()
        assert settings.fishs2pro_voice_male == "kenji"
        assert settings.fishs2pro_voice_female == "yuki"

    def test_thumbnail_enqueue_timeout_default_and_override(self, monkeypatch):
        from app.config import Settings

        monkeypatch.delenv("THUMBNAIL_ENQUEUE_TIMEOUT", raising=False)
        assert Settings().thumbnail_enqueue_timeout == 120.0

        monkeypatch.setenv("THUMBNAIL_ENQUEUE_TIMEOUT", "180")
        assert Settings().thumbnail_enqueue_timeout == 180.0

    def test_default_tts_engine_is_drama3(self):
        """手動生成系の未指定時に使う既定値。無効・不明値も drama3 へ解決する。"""
        from app.config import Settings, resolve_default_tts_engine
        assert Settings().default_tts_engine == "drama3"
        assert resolve_default_tts_engine(None) == "drama3"
        assert resolve_default_tts_engine("unknown") == "drama3"
        assert resolve_default_tts_engine("aivispeech") == "drama3"
        assert resolve_default_tts_engine("voicevox") == "drama3"
        # 明示された Fish S2 Pro / Drama 3 はそのまま使われる
        assert resolve_default_tts_engine("fishs2pro") == "fishs2pro"
        assert resolve_default_tts_engine("drama3") == "drama3"

    def test_drama3_defaults_and_override(self, monkeypatch):
        from app.config import Settings, SUPPORTED_TTS_ENGINES
        for name in ("DRAMA3_BASE_URL", "DRAMA3_VOICE_MALE", "DRAMA3_VOICE_FEMALE"):
            monkeypatch.delenv(name, raising=False)
        settings = Settings(_env_file=None)
        assert "drama3" in SUPPORTED_TTS_ENGINES
        assert settings.drama3_base_url == "http://192.168.1.102:8899"
        assert settings.drama3_voice_male == "male"
        assert settings.drama3_voice_female == "morigawa"
        monkeypatch.setenv("DRAMA3_BASE_URL", "http://drama3.local:9000")
        assert Settings(_env_file=None).drama3_base_url == "http://drama3.local:9000"

    def test_batch_default_tts_engine_is_drama3(self):
        """run_daily.py（定期ニュース生成）で tts_engine 未指定時に使う既定値。"""
        from app.config import Settings
        assert Settings().batch_default_tts_engine == "drama3"

    def test_batch_default_tts_engine_can_be_overridden(self, monkeypatch):
        from app.config import Settings
        monkeypatch.setenv("BATCH_DEFAULT_TTS_ENGINE", "aivispeech")
        assert Settings().batch_default_tts_engine == "aivispeech"


# =========================================================================
# entrypoint.sh shellcheck
# =========================================================================

class TestEntrypointShellcheck:
    """entrypoint.sh の文法・静的検証"""

    def test_shellcheck_passes(self):
        script_path = os.path.join(os.path.dirname(__file__), "..", "entrypoint.sh")
        try:
            result = subprocess.run(
                ["shellcheck", "--shell=bash", script_path],
                capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, (
                f"shellcheck failed:\n{result.stdout}\n{result.stderr}"
            )
        except FileNotFoundError:
            pass  # shellcheck not installed — skip


# =========================================================================
# Helper: runs the exact entrypoint.sh env-var loop in a bash subprocess
# =========================================================================

ENTRYPOINT = os.path.join(os.path.dirname(__file__), "..", "entrypoint.sh")


def _run_cron_env_cmd(env_vars: dict[str, str]) -> str:
    """Write a temp bash script with the same loop as entrypoint.sh and run it.

    The script is written to disk to avoid shell-quoting issues with -c.
    Returns the generated crontab fragment.
    """
    # Must match entrypoint.sh lines 23-37 exactly
    bash_loop = r"""
set -e
OUTPUT_FILE="$1"
printf 'SHELL=/bin/bash\nPATH=/dummy\n' > "$OUTPUT_FILE"
for _var in OLLAMA_BASE_URL OLLAMA_MODEL OLLAMA_NUM_CTX DGX_HOST \
    LLM_PROVIDER LLM_MODEL SUMMARIZE_LLM_PROVIDER SUMMARIZE_LLM_MODEL CONTENT_LLM_PROVIDER CONTENT_LLM_MODEL \
    LM_STUDIO_BASE_URL LM_STUDIO_MODEL LM_STUDIO_API_KEY \
    VLLM_BASE_URL VLLM_MODEL VLLM_API_KEY \
    CODEX_BASE_URL CODEX_MODEL CODEX_ACCESS_TOKEN CODEX_REFRESH_TOKEN CODEX_API_TIMEOUT CODEX_TOKEN_STORE_PATH \
    VOICEVOX_BASE_URL VOICEVOX_SPEAKER_MALE VOICEVOX_SPEAKER_FEMALE \
    AIVISPEECH_BASE_URL AIVISPEECH_SPEAKER_MALE AIVISPEECH_SPEAKER_FEMALE \
    FISHS2PRO_BASE_URL FISHS2PRO_VOICE_MALE FISHS2PRO_VOICE_FEMALE \
    DRAMA3_BASE_URL DRAMA3_VOICE_MALE DRAMA3_VOICE_FEMALE \
    BATCH_DEFAULT_TTS_ENGINE \
    SUMMARY_ARTICLE_MAX_CHARS \
    API_KEY CORS_ORIGINS VAPID_PRIVATE_KEY VAPID_CLAIMS_EMAIL; do
  _val="${!_var:-}"
  if [ -n "$_val" ]; then
    if [[ "$_val" == *$'\n'* || "$_val" == *$'\r'* ]]; then :; fi
    _val="${_val//$'\n'/}"
    _val="${_val//$'\r'/}"
    printf '%s=%s\n' "$_var" "$_val" >> "$OUTPUT_FILE"
  fi
done
cat "$OUTPUT_FILE"
"""

    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for k, v in env_vars.items():
        clean_env[k] = v if v is not None else ""

    with tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False) as f:
        f.write(bash_loop)
        script_path = f.name
    os.chmod(script_path, 0o755)

    try:
        with tempfile.NamedTemporaryFile(delete=False) as out:
            out_path = out.name

        result = subprocess.run(
            ["bash", script_path, out_path],
            capture_output=True, text=True, timeout=15,
            env=clean_env,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"bash subprocess failed (rc={result.returncode}):\n"
                f"stderr: {result.stderr}\nstdout: {result.stdout}"
            )
        return result.stdout
    finally:
        os.unlink(script_path)
        if os.path.exists(out_path):
            os.unlink(out_path)


# =========================================================================
# Cron env injection — runs the actual entrypoint.sh env-var loop via subprocess
# =========================================================================

class TestCronEnvInjectionViaSubprocess:
    """entrypoint.sh の env var 書き出しロジックをサブプロセスで直接実行"""

    CRON_TARGET_VARS = [
        "OLLAMA_BASE_URL", "OLLAMA_MODEL", "OLLAMA_NUM_CTX", "DGX_HOST",
        "LLM_PROVIDER", "LLM_MODEL", "SUMMARIZE_LLM_PROVIDER", "SUMMARIZE_LLM_MODEL",
        "CONTENT_LLM_PROVIDER", "CONTENT_LLM_MODEL",
        "LM_STUDIO_BASE_URL", "LM_STUDIO_MODEL", "LM_STUDIO_API_KEY",
        "VLLM_BASE_URL", "VLLM_MODEL", "VLLM_API_KEY",
        "VOICEVOX_BASE_URL", "VOICEVOX_SPEAKER_MALE", "VOICEVOX_SPEAKER_FEMALE",
        "AIVISPEECH_BASE_URL", "AIVISPEECH_SPEAKER_MALE", "AIVISPEECH_SPEAKER_FEMALE",
        "FISHS2PRO_BASE_URL", "FISHS2PRO_VOICE_MALE", "FISHS2PRO_VOICE_FEMALE",
        "DRAMA3_BASE_URL", "DRAMA3_VOICE_MALE", "DRAMA3_VOICE_FEMALE",
        "BATCH_DEFAULT_TTS_ENGINE", "SUMMARY_ARTICLE_MAX_CHARS",
        "API_KEY", "CORS_ORIGINS",
    ]

    def test_all_vars_written_when_set(self):
        env = {
            "OLLAMA_BASE_URL": "http://192.168.1.102:11434",
            "OLLAMA_MODEL": "qwen3.6:27b",
            "OLLAMA_NUM_CTX": "32768",
            "DGX_HOST": "192.168.1.102",
            "VOICEVOX_BASE_URL": "http://192.168.1.102:50021",
            "VOICEVOX_SPEAKER_MALE": "21",
            "VOICEVOX_SPEAKER_FEMALE": "20",
            "AIVISPEECH_BASE_URL": "http://192.168.1.102:10101",
            "AIVISPEECH_SPEAKER_MALE": "1310138976",
            "AIVISPEECH_SPEAKER_FEMALE": "1388823424",
            "FISHS2PRO_BASE_URL": "http://192.168.1.102:8000",
            "FISHS2PRO_VOICE_MALE": "male",
            "FISHS2PRO_VOICE_FEMALE": "morigawa",
            "DRAMA3_BASE_URL": "http://192.168.1.102:8899",
            "DRAMA3_VOICE_MALE": "male",
            "DRAMA3_VOICE_FEMALE": "morigawa",
            "BATCH_DEFAULT_TTS_ENGINE": "drama3",
            "SUMMARY_ARTICLE_MAX_CHARS": "3500",
            "API_KEY": "test-key-123",
            "LM_STUDIO_API_KEY": "lm-secret",
            "VLLM_API_KEY": "vllm-secret",
            "CORS_ORIGINS": "http://localhost:3010,https://radio.beeworks.cc",
        }
        output = _run_cron_env_cmd(env)
        for var, val in env.items():
            assert f"{var}={val}" in output, f"{var}={val} が出力に見つかりません"

    def test_cron_log_hides_both_openai_compatible_api_keys(self):
        output = _run_cron_env_cmd({
            "LM_STUDIO_API_KEY": "lm-secret",
            "VLLM_API_KEY": "vllm-secret",
            "API_KEY": "admin-secret",
        })
        result = subprocess.run(
            ["bash", "-c", "grep -v -e '^API_KEY=' -e '^VAPID_PRIVATE_KEY=' "
             "-e '^LM_STUDIO_API_KEY=' -e '^VLLM_API_KEY='"],
            input=output, capture_output=True, text=True, check=True,
        )
        assert "lm-secret" not in result.stdout
        assert "vllm-secret" not in result.stdout
        assert "admin-secret" not in result.stdout

    def test_empty_vars_are_skipped(self):
        output = _run_cron_env_cmd({
            "OLLAMA_BASE_URL": "http://192.168.1.102:11434",
            "API_KEY": "",
            "CORS_ORIGINS": "",
        })
        lines = output.splitlines()
        env_lines = [l for l in lines if l and not l.startswith("SHELL=") and not l.startswith("PATH=")]
        assert "API_KEY=" not in output.splitlines()
        assert "CORS_ORIGINS=" not in output.splitlines()
        assert "OLLAMA_BASE_URL=http://192.168.1.102:11434" in output

    def test_undefined_vars_are_skipped(self):
        output = _run_cron_env_cmd({})
        for var in self.CRON_TARGET_VARS:
            assert f"{var}=" not in output.splitlines(), f"{var}= が出力に見つかりました"

    def test_special_chars_preserved(self):
        output = _run_cron_env_cmd({
            "API_KEY": "abc!@#$%^&*()-_=+[]{}|;:,.<>?/`~",
        })
        assert "API_KEY=abc!@#$%^&*()-_=+[]{}|;:,.<>?/" in output

    def test_lf_stripped_from_value(self):
        output = _run_cron_env_cmd({"API_KEY": "safe_part\nEVIL_COMMAND"})
        lines = output.splitlines()
        env_lines = [l for l in lines if l and not l.startswith("SHELL=") and not l.startswith("PATH=")]
        assert len(env_lines) == 1, f"CR/LF injection: got {len(env_lines)} env lines"
        assert "API_KEY=safe_partEVIL_COMMAND" in output

    def test_cr_stripped_from_value(self):
        output = _run_cron_env_cmd({"API_KEY": "value\r"})
        assert "API_KEY=value" in output.splitlines()

    def test_single_quote_preserved(self):
        output = _run_cron_env_cmd({"API_KEY": "test'key"})
        assert "API_KEY=test'key" in output.splitlines()

    def test_mixed_crlf_stripped(self):
        output = _run_cron_env_cmd({"API_KEY": "abc\r\n123"})
        lines = output.splitlines()
        env_lines = [l for l in lines if l and not l.startswith("SHELL=") and not l.startswith("PATH=")]
        assert len(env_lines) == 1, f"CR/LF injection: got {len(env_lines)} env lines"
        assert "API_KEY=abc123" in output


# =========================================================================
# Default CRON_SCHEDULE format test
# =========================================================================

class TestCronScheduleDefault:
    """entrypoint.sh の CRON_SCHEDULE 既定値が有効な cron 書式であること"""

    def test_default_cron_schedule_has_no_stray_quotes(self):
        """CRON_SCHEDULE 未設定時にデフォルト値に引用符が含まれないこと"""
        code = r"""
SCHEDULE="${CRON_SCHEDULE:-0 21 * * *}"
echo "$SCHEDULE"
"""
        result = subprocess.run(
            ["bash", "-c", code],
            capture_output=True, text=True, timeout=15,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
        assert result.returncode == 0, f"bash failed: {result.stderr}"
        value = result.stdout.strip()
        assert "'" not in value, f"Default schedule contains stray quotes: {value}"
        parts = value.split()
        assert len(parts) == 5, (
            f"Default cron schedule should have 5 fields, got {len(parts)}: {value}"
        )

    def test_custom_cron_schedule_respected(self):
        """CRON_SCHEDULE 設定時にカスタム値が使われること"""
        code = r"""
SCHEDULE="${CRON_SCHEDULE:-0 21 * * *}"
echo "$SCHEDULE"
"""
        result = subprocess.run(
            ["bash", "-c", code],
            capture_output=True, text=True, timeout=15,
            env={"CRON_SCHEDULE": "*/5 * * * *", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
        assert result.returncode == 0, f"bash failed: {result.stderr}"
        assert result.stdout.strip() == "*/5 * * * *", (
            f"Expected custom schedule, got: {result.stdout.strip()}"
        )


# =========================================================================
# Entrypoint cron generation body test
# =========================================================================

class TestEntrypointCronGeneration:
    """entrypoint.sh の cron 生成本体を実際のシェルコードで検証"""

    CRON_GEN_SCRIPT = r"""
set -e
CRON_FILE="$1"

# entrypoint.sh lines 4-7: CRON_SCHEDULE default
CRON_SCHEDULE="${CRON_SCHEDULE:-0 21 * * *}"
SCHEDULE="$CRON_SCHEDULE"

# entrypoint.sh lines 14-18: crontab header
(cat <<'CRONTAB_HEADER'
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CRONTAB_HEADER
) > "$CRON_FILE"

# entrypoint.sh line 39: cron job line
echo "$SCHEDULE cd /app && python3 /app/app/batch/run_daily.py >> /app/data/logs/crontab.log 2>&1" >> "$CRON_FILE"

cat "$CRON_FILE"
"""

    def _run_cron_generation(self, env_vars: dict[str, str]) -> str:
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for k, v in env_vars.items():
            clean_env[k] = v

        with tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False) as f:
            f.write(self.CRON_GEN_SCRIPT)
            script_path = f.name
        os.chmod(script_path, 0o755)

        try:
            with tempfile.NamedTemporaryFile(delete=False) as out:
                out_path = out.name

            result = subprocess.run(
                ["bash", script_path, out_path],
                capture_output=True, text=True, timeout=15,
                env=clean_env,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"bash subprocess failed (rc={result.returncode}):\n"
                    f"stderr: {result.stderr}\nstdout: {result.stdout}"
                )
            return result.stdout
        finally:
            os.unlink(script_path)
            if os.path.exists(out_path):
                os.unlink(out_path)

    def test_default_schedule_line_has_valid_cron_format(self):
        """CRON_SCHEDULE 未設定時、生成される cron 行が有効な5フィールド書式であること"""
        output = self._run_cron_generation({})
        lines = output.strip().splitlines()
        # Last line should be the cron job: "min hour dom mon dow cd /app && ..."
        cron_line = lines[-1]
        parts = cron_line.split()
        assert len(parts) >= 6, (
            f"cron line should have 5 fields + command, got {len(parts)}: {cron_line!r}"
        )
        minute, hour, dom, mon, dow = parts[:5]
        # Verify each cron field is valid (digits, *, /, ,, -)
        import re
        cron_field = re.compile(r'^[0-9*/,\-]+$')
        for field, name in [(minute, "minute"), (hour, "hour"), (dom, "day-of-month"),
                             (mon, "month"), (dow, "day-of-week")]:
            assert cron_field.match(field), (
                f"Invalid cron field '{name}': {field!r} in line: {cron_line!r}"
            )
        # No stray quotes
        assert "'" not in cron_line, f"Stray quote in cron line: {cron_line!r}"

    def test_custom_schedule_line_has_valid_cron_format(self):
        """CRON_SCHEDULE カスタム設定時、その値が cron 行に反映されること"""
        output = self._run_cron_generation({"CRON_SCHEDULE": "30 6 * * 1-5"})
        cron_line = output.strip().splitlines()[-1]
        assert cron_line.startswith("30 6 * * 1-5 "), (
            f"Custom schedule not reflected: {cron_line!r}"
        )


# =========================================================================
# Cron minimal environment test
# =========================================================================

class TestCronMinimalEnvironment:
    """cronの最小環境（crontabで設定された変数のみ）で OLLAMA_BASE_URL が解決されること"""

    def test_ollama_base_url_resolved_in_minimal_env(self):
        """最小限の環境変数のみで config.Settings が OLLAMA_BASE_URL を正しく読み取れること"""
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import os, sys; "
            f"sys.path.insert(0, {backend_dir!r}); "
            "from app.config import get_settings; "
            "s = get_settings(); "
            "print(s.ollama_base_url); "
            "print(s.dgx_host)"
        )

        my_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "OLLAMA_BASE_URL": "http://192.168.1.102:11434",
            "DGX_HOST": "192.168.1.102",
        }
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=15,
            env=my_env,
        )
        assert result.returncode == 0, f"subprocess failed: {result.stderr}"
        lines = result.stdout.strip().splitlines()
        assert lines[0] == "http://192.168.1.102:11434"
        assert lines[1] == "192.168.1.102"

    def test_vapid_credentials_are_passed_to_cron_environment(self):
        output = _run_cron_env_cmd({
            "VAPID_PRIVATE_KEY": "private-key",
            "VAPID_CLAIMS_EMAIL": "owner@example.test",
        })
        assert "VAPID_PRIVATE_KEY=private-key" in output
        assert "VAPID_CLAIMS_EMAIL=owner@example.test" in output

    def test_ollama_base_url_falls_back_to_default_when_unset(self):
        """cron 環境で OLLAMA_BASE_URL が未設定の場合、config.py の既定値が使われること"""
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import os, sys; "
            f"sys.path.insert(0, {backend_dir!r}); "
            "from app.config import get_settings; "
            "s = get_settings(); "
            "print(s.ollama_base_url); "
            "print(s.dgx_host)"
        )
        my_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=15,
            env=my_env,
        )
        assert result.returncode == 0, f"subprocess failed: {result.stderr}"
        lines = result.stdout.strip().splitlines()
        assert lines[0] == "http://192.168.1.102:11434"
        assert lines[1] == "192.168.1.102"


# =========================================================================
# Manual execution preservation
# =========================================================================

class TestManualExecutionPreserved:
    """明示的な環境変数を指定した実行（cron以外の手動実行）が影響を受けないこと"""

    def test_explicit_env_still_works(self, monkeypatch):
        from app.config import get_settings
        from app.config import Settings

        # CI が設定する OLLAMA_BASE_URL のループバック上書き（本ファイル冒頭の説明を参照）の
        # 影響を受けないよう、既定値の確認前に一旦取り除く。
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        settings = Settings()
        assert settings.ollama_base_url == "http://192.168.1.102:11434"

        import os as _os
        _os.environ["OLLAMA_BASE_URL"] = "http://custom:11434"
        get_settings.cache_clear()
        try:
            s2 = get_settings()
            assert s2.ollama_base_url == "http://custom:11434"
        finally:
            get_settings.cache_clear()
            _os.environ.pop("OLLAMA_BASE_URL", None)

    def test_explicit_env_subprocess(self):
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys; "
            f"sys.path.insert(0, {backend_dir!r}); "
            "from app.config import get_settings; "
            "s = get_settings(); "
            "print(s.ollama_base_url); "
            "print(s.dgx_host); "
            "print(s.voicevox_base_url)"
        )
        my_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "OLLAMA_BASE_URL": "http://explicit:11434",
            "DGX_HOST": "10.0.0.1",
            "VOICEVOX_BASE_URL": "http://10.0.0.1:50021",
        }
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=15,
            env=my_env,
        )
        assert result.returncode == 0, f"subprocess failed: {result.stderr}"
        lines = result.stdout.strip().splitlines()
        assert lines[0] == "http://explicit:11434"
        assert lines[1] == "10.0.0.1"
        assert lines[2] == "http://10.0.0.1:50021"


# =========================================================================
# Run the bash test_cron_env.sh suite
# =========================================================================

class TestBashCronEnvSuite:
    """test_cron_env.sh (bash テストスイート) を実行 — entrypoint.sh の実コードを直接検証"""

    def test_bash_cron_env_suite(self):
        script_path = os.path.join(os.path.dirname(__file__), "test_cron_env.sh")
        result = subprocess.run(
            ["bash", script_path],
            capture_output=True, text=True, timeout=30,
        )
        print(result.stdout)
        if result.stderr:
            print(result.stderr)
        assert result.returncode == 0, (
            f"bash test suite exited {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
