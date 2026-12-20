from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings


FISHS2PRO_TTS_ENGINE = "fishs2pro"
DRAMA3_TTS_ENGINE = "drama3"
DISABLED_TTS_ENGINES = frozenset({"aivispeech", "voicevox"})
SUPPORTED_TTS_ENGINES = frozenset(
    {DRAMA3_TTS_ENGINE, FISHS2PRO_TTS_ENGINE, "aivispeech", "voicevox"}
)
# Fish S2 Pro と同じ API 形状・運用（無音付与・リトライ・44.1kHz）を共有するエンジン。
FISH_FAMILY_TTS_ENGINES = frozenset({DRAMA3_TTS_ENGINE, FISHS2PRO_TTS_ENGINE})


def resolve_default_tts_engine(engine: str | None) -> str:
    """無効・不明な設定値を、現在利用可能な既定エンジンへ解決する。"""
    if engine in SUPPORTED_TTS_ENGINES and engine not in DISABLED_TTS_ENGINES:
        return engine
    return DRAMA3_TTS_ENGINE


class Settings(BaseSettings):
    app_env: str = "development"
    api_port: int = 8010
    web_port: int = 3010
    database_url: str = "sqlite:////app/data/mynews-radio.db"
    log_level: str = "INFO"
    cors_origins: str = "http://localhost:3010,https://radio.beeworks.cc"
    dgx_host: str = "192.168.1.102"
    ollama_base_url: str = "http://192.168.1.102:11434"
    ollama_model: str = "qwen3.6:35b"
    summary_article_max_chars: int = Field(default=4000, ge=1)
    lm_studio_base_url: str = "http://127.0.0.1:1234"
    lm_studio_model: str = ""
    lm_studio_api_key: str = ""
    vllm_base_url: str = "http://127.0.0.1:8000"
    vllm_model: str = ""
    vllm_api_key: str = ""
    sglang_base_url: str = "http://127.0.0.1:8888"
    sglang_model: str = ""
    sglang_api_key: str = ""
    codex_base_url: str = "https://chatgpt.com/backend-api/codex"
    codex_model: str = "gpt-5.4"
    codex_access_token: str = ""
    codex_refresh_token: str = ""
    codex_api_timeout: float = 600.0
    codex_token_store_path: str = "data/codex_tokens.json"
    llm_provider: str = "ollama"
    # フェーズ別LLM。未指定時の要約は、設定済みならvLLM、そうでなければ
    # 既存のローカルLLM(llm_provider)へフォールバックする。
    summarize_llm_provider: str | None = None
    summarize_llm_model: str | None = None
    content_llm_provider: str | None = "codex"
    content_llm_model: str | None = None
    llm_connect_timeout: float = 2.0
    llm_response_timeout: float = 5.0
    voicevox_base_url: str = "http://192.168.1.102:50021"
    voicevox_speaker_male: int = 11
    voicevox_speaker_female: int = 2
    aivispeech_base_url: str = "http://192.168.1.102:10101"
    aivispeech_speaker_male: int = 1310138976   # 阿井田 茂 ノーマル
    #aivispeech_speaker_male: int = 5306848      # 猩々博士（雑談ボイス）ノーマル
    aivispeech_speaker_female: int = 1388823424  # 湊音エル ノーマル
    fishs2pro_base_url: str = "http://192.168.1.102:8000"
    fishs2pro_voice_male: str = "male"
    fishs2pro_voice_female: str = "morigawa"
    drama3_base_url: str = "http://192.168.1.102:8899"
    drama3_voice_male: str = "male"
    drama3_voice_female: str = "morigawa"
    fishs2pro_voice_sample_dir: str = "/app/data/voice-samples"
    mc_photos_dir: str = "/app/data/mc-photos"
    thumbnail_service_url: str = "http://192.168.1.102:8501"
    thumbnail_http_timeout: float = Field(default=10.0, gt=0)
    thumbnail_enqueue_timeout: float = Field(default=120.0, gt=0)
    thumbnail_poll_interval: float = Field(default=5.0, gt=0)
    thumbnail_job_timeout: float = Field(default=900.0, gt=0)
    # Max wait for the shared .102 busy gate; on expiry the phase runs without it.
    dgx_busy_wait_timeout: float = Field(default=300.0, gt=0)
    mc_photos_dir: str = "/app/data/mc-photos"
    api_key: str = ""
    proxy_client_ip_hmac_secret: str = ""
    cookie_secure: bool = True
    default_tts_engine: str = DRAMA3_TTS_ENGINE
    # 定期ニュース生成（run_daily.py）でエンジン未指定時に使う既定値。
    # 未指定時は default_tts_engine と同じく Drama 3 を使用する。
    batch_default_tts_engine: str = DRAMA3_TTS_ENGINE
    episode_retention_days: int = 30
    jingle_opening_path: str = "/app/data/jingles/opening.mp3"
    jingle_ending_path: str = "/app/data/jingles/ending.mp3"
    jingle_transition_path: str = "/app/data/jingles/transition.mp3"
    jingle_news_no_tonari_opening_path: str = "/app/data/jingles/news-no-tonari.mp3"
    jingle_news_no_tonari_ending_path: str = "/app/data/jingles/news-no-tonari.mp3"
    generate_rate_limit: str = "5/minute"
    max_queued_jobs: int = Field(default=3, ge=0)
    push_rate_limit: str = "30/minute"
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_claims_email: str = ""
    rss_base_url: str = "http://localhost:8010"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    public_base_url: str = "https://radio.beeworks.cc"
    jingle_duration: float = 10.0
    jingle_fade_duration: float = 1.0

    model_config = {
        "env_file": ".env",
        "case_sensitive": False,
    }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
