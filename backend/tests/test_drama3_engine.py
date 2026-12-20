"""Drama 3 エンジン分岐（synthesize_episode / 話者解決 / 無音付与）のテスト。"""
import json
import wave
from types import SimpleNamespace
from unittest.mock import patch


def _settings():
    return SimpleNamespace(
        default_tts_engine="drama3",
        drama3_base_url="http://drama3.test",
        drama3_voice_male="male",
        drama3_voice_female="morigawa",
        fishs2pro_base_url="http://fish.test",
        fishs2pro_voice_male="fish-male",
        fishs2pro_voice_female="fish-female",
        aivispeech_base_url="http://aivispeech.test",
        voicevox_base_url="http://voicevox.test",
        aivispeech_speaker_male=10,
        aivispeech_speaker_female=20,
        voicevox_speaker_male=11,
        voicevox_speaker_female=2,
        jingle_transition_path="",
    )


def _write_wav(output_path: str) -> None:
    with wave.open(output_path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(44100)
        wav.writeframes(b"\0\0" * 10)


def _episode(tmp_path, lines):
    episode_dir = tmp_path / "episode"
    episode_dir.mkdir()
    (episode_dir / "script.json").write_text(json.dumps({"lines": lines}), encoding="utf-8")
    return episode_dir


def _fake_client(record, fail_first=False):
    class FakeClient:
        def __init__(self, base_url, voice_male=None, voice_female=None, voice_overrides=None):
            record["init"] = (base_url, voice_male, voice_female)

        def synthesize_line(self, text, speaker, output_path, delivery="neutral"):
            record["calls"] = record.get("calls", 0) + 1
            if fail_first and record["calls"] == 1:
                return False
            _write_wav(output_path)
            return True

        def close(self):
            pass

    return FakeClient


def test_drama3_engine_uses_drama3_client_with_drama3_settings(tmp_path):
    from app.batch.synthesize_voicevox import synthesize_episode

    episode_dir = _episode(tmp_path, [{"text": "本文", "speaker": "female"}])
    drama3, fish = {}, {}
    with patch("app.batch.synthesize_voicevox.get_settings", return_value=_settings()), \
         patch("app.batch.synthesize_voicevox.Drama3Client", _fake_client(drama3)), \
         patch("app.batch.synthesize_voicevox.FishS2ProClient", _fake_client(fish)):
        assert synthesize_episode(str(episode_dir), tts_engine="drama3") == 1

    assert drama3["init"] == ("http://drama3.test", "male", "morigawa")
    assert "init" not in fish
    assert (episode_dir / "lines" / "001.wav").is_file()
    assert json.loads((episode_dir / "script.json").read_text(encoding="utf-8"))["tts_engine"] == "drama3"


def test_unspecified_engine_uses_drama3_by_default(tmp_path):
    from app.batch.synthesize_voicevox import synthesize_episode

    episode_dir = _episode(tmp_path, [{"text": "本文", "speaker": "male"}])
    drama3 = {}
    with patch("app.batch.synthesize_voicevox.get_settings", return_value=_settings()), \
         patch("app.batch.synthesize_voicevox.Drama3Client", _fake_client(drama3)):
        assert synthesize_episode(str(episode_dir)) == 1
    assert drama3["init"][0] == "http://drama3.test"


def test_explicit_fishs2pro_still_uses_fish_client(tmp_path):
    from app.batch.synthesize_voicevox import synthesize_episode

    episode_dir = _episode(tmp_path, [{"text": "本文", "speaker": "male"}])
    drama3, fish = {}, {}
    with patch("app.batch.synthesize_voicevox.get_settings", return_value=_settings()), \
         patch("app.batch.synthesize_voicevox.resolve_tts_speakers", return_value=("fish-male", "fish-female")), \
         patch("app.batch.synthesize_voicevox.Drama3Client", _fake_client(drama3)), \
         patch("app.batch.synthesize_voicevox.FishS2ProClient", _fake_client(fish)):
        assert synthesize_episode(str(episode_dir), tts_engine="fishs2pro") == 1

    assert fish["init"] == ("http://fish.test", "fish-male", "fish-female")
    assert "init" not in drama3


def test_drama3_retries_failed_line_like_fishs2pro(tmp_path):
    from app.batch.synthesize_voicevox import synthesize_episode

    episode_dir = _episode(tmp_path, [{"text": "本文", "speaker": "male"}])
    drama3 = {}
    with patch("app.batch.synthesize_voicevox.get_settings", return_value=_settings()), \
         patch("app.batch.synthesize_voicevox.Drama3Client", _fake_client(drama3, fail_first=True)), \
         patch("app.batch.synthesize_voicevox.time.sleep"):
        assert synthesize_episode(str(episode_dir), tts_engine="drama3") == 1
    assert drama3["calls"] == 2


def test_drama3_returns_zero_when_server_keeps_failing(tmp_path):
    """合成が全て失敗した場合は成功0件を返し、既存の失敗処理に乗る。"""
    from app.batch.synthesize_voicevox import synthesize_episode

    class AlwaysFail:
        def __init__(self, *args, **kwargs):
            pass

        def synthesize_line(self, *args, **kwargs):
            return False

        def close(self):
            pass

    episode_dir = _episode(tmp_path, [{"text": "本文", "speaker": "male"}])
    with patch("app.batch.synthesize_voicevox.get_settings", return_value=_settings()), \
         patch("app.batch.synthesize_voicevox.Drama3Client", AlwaysFail), \
         patch("app.batch.synthesize_voicevox.time.sleep"):
        assert synthesize_episode(str(episode_dir), tts_engine="drama3") == 0


def test_resolve_tts_speakers_for_drama3_uses_config(monkeypatch):
    from app.config import get_settings
    from app.services.settings_service import resolve_tts_speakers

    monkeypatch.setenv("DRAMA3_VOICE_MALE", "kenji")
    monkeypatch.setenv("DRAMA3_VOICE_FEMALE", "yuki")
    get_settings.cache_clear()
    try:
        assert resolve_tts_speakers("drama3") == ("kenji", "yuki")
    finally:
        get_settings.cache_clear()


def test_determine_tts_config_for_drama3():
    from app.batch.radio_pipeline import _determine_tts_config
    from app.config import get_settings

    config = _determine_tts_config("drama3")
    assert config["tts_engine"] == "drama3"
    assert config["base_url"] == get_settings().drama3_base_url


def test_generate_api_resolves_drama3_explicitly():
    from app.api.generate import _resolve_tts_engine

    assert _resolve_tts_engine("drama3", "fishs2pro") == "drama3"
    assert _resolve_tts_engine("fishs2pro", "drama3") == "fishs2pro"
    assert _resolve_tts_engine(None, "drama3") == "drama3"


def test_profile_voice_overrides_for_drama3_reuse_fish_voice_names():
    from dataclasses import replace
    from app.programs.profiles import RADIO_TWO_PERSON, profile_voice_overrides

    cast = (replace(RADIO_TWO_PERSON.cast[0], voice_fishs2pro="cast-male"),) + RADIO_TWO_PERSON.cast[1:]
    profile = replace(RADIO_TWO_PERSON, cast=cast)
    assert profile_voice_overrides(profile, "drama3")[cast[0].key] == "cast-male"
