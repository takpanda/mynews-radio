#!/usr/bin/env bash
set -e

# Load CRON_SCHEDULE from env (default: 6:00 AM JST = 0 6 * * * in UTC+9)
# Format: minute hour day-of-month month day-of-week
SCHEDULE="${CRON_SCHEDULE:-0 21 * * *}"

echo "[entrypoint] CRON_SCHEDULE=$SCHEDULE (crontab timezone offset applied for JST)"

# Set up /app/data/logs/batch directory
mkdir -p /app/data/logs/batch

# Write crontab (cron uses container TZ)
(cat <<'CRONTAB_HEADER'
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CRONTAB_HEADER
) > /etc/cron.d/mynews-batch

# Write environment variables for cron jobs
# Note: only non-empty values are written; empty/undefined vars are skipped.
# CR/LF characters are stripped to prevent cron definition injection.
for _var in OLLAMA_BASE_URL OLLAMA_MODEL OLLAMA_NUM_CTX DGX_HOST \
    LLM_PROVIDER LLM_MODEL SUMMARIZE_LLM_PROVIDER SUMMARIZE_LLM_MODEL CONTENT_LLM_PROVIDER CONTENT_LLM_MODEL \
    LM_STUDIO_BASE_URL LM_STUDIO_MODEL LM_STUDIO_API_KEY \
    VLLM_BASE_URL VLLM_MODEL VLLM_API_KEY \
    SGLANG_BASE_URL SGLANG_MODEL SGLANG_API_KEY \
    CODEX_BASE_URL CODEX_MODEL CODEX_ACCESS_TOKEN CODEX_REFRESH_TOKEN CODEX_API_TIMEOUT CODEX_TOKEN_STORE_PATH \
    VOICEVOX_BASE_URL VOICEVOX_SPEAKER_MALE VOICEVOX_SPEAKER_FEMALE \
    AIVISPEECH_BASE_URL AIVISPEECH_SPEAKER_MALE AIVISPEECH_SPEAKER_FEMALE \
    FISHS2PRO_BASE_URL FISHS2PRO_VOICE_MALE FISHS2PRO_VOICE_FEMALE \
    DRAMA3_BASE_URL DRAMA3_VOICE_MALE DRAMA3_VOICE_FEMALE \
    BATCH_DEFAULT_TTS_ENGINE \
    SUMMARY_ARTICLE_MAX_CHARS \
    API_KEY CORS_ORIGINS VAPID_PRIVATE_KEY VAPID_CLAIMS_EMAIL \
    TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID PUBLIC_BASE_URL; do
  _val="${!_var:-}"
  if [ -n "$_val" ]; then
    if [[ "$_val" == *$'\n'* || "$_val" == *$'\r'* ]]; then
      echo "[entrypoint] WARNING: CR/LF stripped from $_var for cron safety" >&2
    fi
    # Strip CR/LF to prevent cron definition injection
    _val="${_val//$'\n'/}"
    _val="${_val//$'\r'/}"
    printf '%s=%s\n' "$_var" "$_val" >> /etc/cron.d/mynews-batch
  fi
done

echo "$SCHEDULE cd /app && python3 /app/app/batch/run_daily.py >> /app/data/logs/crontab.log 2>&1" >> /etc/cron.d/mynews-batch
# 週末ダイジェスト: 毎週日曜 8:00 JST（cronはUTC基準のため土曜 23:00）。DIGEST_CRON_SCHEDULE で上書き可。
DIGEST_SCHEDULE="${DIGEST_CRON_SCHEDULE:-0 23 * * 6}"
echo "$DIGEST_SCHEDULE cd /app && python3 /app/app/batch/run_weekly_digest.py >> /app/data/logs/crontab.log 2>&1" >> /etc/cron.d/mynews-batch
# 配信は常駐ワーカーではなく、短周期cronでOutboxを処理する。
echo "* * * * * cd /app && python3 /app/app/batch/deliver_notifications.py >> /app/data/logs/crontab.log 2>&1" >> /etc/cron.d/mynews-batch
chmod 0644 /etc/cron.d/mynews-batch

# Install the crontab
crontab /etc/cron.d/mynews-batch
echo "[entrypoint] crontab installed (secrets masked):"
crontab -l | grep -v -e '^API_KEY=' -e '^VAPID_PRIVATE_KEY=' \
    -e '^LM_STUDIO_API_KEY=' -e '^VLLM_API_KEY=' -e '^SGLANG_API_KEY=' \
    -e '^CODEX_ACCESS_TOKEN=' -e '^CODEX_REFRESH_TOKEN=' \
    -e '^TELEGRAM_BOT_TOKEN=' -e '^TELEGRAM_CHAT_ID='

# Start cron daemon (avoid duplicate startup)
if ! pgrep -x "cron" >/dev/null 2>&1; then
    cron
    echo "[entrypoint] cron started (pid=$(pgrep cron))"
else
    echo "[entrypoint] cron already running, skipping start"
fi

# Ensure the cron log file exists and stream it to Docker logs.
mkdir -p /app/data/logs
touch /app/data/logs/crontab.log
tail -F /app/data/logs/crontab.log &

# Start uvicorn
exec uvicorn app.main:app --host 0.0.0.0 --port 8010 --reload
