import asyncio
import time
from unittest.mock import MagicMock

import httpx
import pytest

from app.services import llm_provider
from app.services.llm_provider import LlmProviderValidationError, ProviderConfig


def _configs(monkeypatch):
    monkeypatch.setattr(llm_provider, "provider_configs", lambda: {
        "ollama": ProviderConfig("ollama", "http://ollama.internal:11434", "configured-model", True),
        "lm_studio": ProviderConfig("lm_studio", "http://lm.internal:1234", "", False),
        "vllm": ProviderConfig("vllm", "http://vllm.internal:8000", "", False),
    })
    llm_provider.clear_provider_cache()


def test_model_override_requires_discovered_model(monkeypatch):
    _configs(monkeypatch)
    async def unavailable(config):
        return {"provider": config.name, "models": [], "available": False}
    monkeypatch.setattr(llm_provider, "_fetch", unavailable)
    with pytest.raises(ValueError, match="not available"):
        llm_provider.validate_provider_model("ollama", "unknown")


def test_configured_model_is_allowed_when_provider_unreachable(monkeypatch):
    _configs(monkeypatch)
    result = llm_provider.validate_provider_model("ollama", "configured-model")
    assert result.model == "configured-model"


def test_responses_provider_accepts_model_override_without_discovery(monkeypatch):
    _configs(monkeypatch)
    codex = ProviderConfig(
        "codex", "https://chatgpt.com/backend-api/codex", "gpt-5.4",
        responses_api=True, access_token="access", refresh_token="refresh",
    )
    monkeypatch.setattr(llm_provider, "provider_configs", lambda: {"codex": codex})
    monkeypatch.setattr(llm_provider, "_fetch", lambda _config: (_ for _ in ()).throw(
        AssertionError("Codex must not use /v1/models discovery")
    ))

    result = llm_provider.validate_provider_model("codex", "gpt-5.3-codex", preflight=True)

    assert result.model == "gpt-5.3-codex"


def test_discovered_override_is_allowed(monkeypatch):
    _configs(monkeypatch)
    monkeypatch.setattr(llm_provider, "_fetch", lambda config: asyncio.sleep(0, result={
        "provider": config.name, "models": ["discovered"], "available": True,
    }))
    assert llm_provider.validate_provider_model("ollama", "discovered").model == "discovered"


@pytest.mark.parametrize(
    ("discovery", "code", "status_code"),
    [
        ({"provider": "lm_studio", "models": [], "available": True}, "llm_model_not_loaded", 422),
        ({"provider": "lm_studio", "models": ["loaded-model"], "available": True}, "llm_model_not_found", 422),
        ({"provider": "lm_studio", "models": [], "available": False}, "llm_provider_unavailable", 503),
    ],
)
def test_lm_studio_preflight_classifies_provider_state(monkeypatch, discovery, code, status_code):
    _configs(monkeypatch)
    monkeypatch.setattr(llm_provider, "_fetch", lambda config: asyncio.sleep(0, result=discovery))

    with pytest.raises(LlmProviderValidationError) as raised:
        llm_provider.validate_provider_model("lm_studio", "requested-model", preflight=True)

    assert raised.value.code == code
    assert raised.value.status_code == status_code


def test_lm_studio_preflight_accepts_loaded_requested_model(monkeypatch):
    _configs(monkeypatch)
    monkeypatch.setattr(
        llm_provider,
        "_fetch",
        lambda config: asyncio.sleep(0, result={
            "provider": "lm_studio", "models": ["requested-model"], "available": True,
        }),
    )

    result = llm_provider.validate_provider_model("lm_studio", "requested-model", preflight=True)

    assert result.model == "requested-model"


def test_lm_studio_preflight_classifies_missing_model_configuration(monkeypatch):
    _configs(monkeypatch)
    monkeypatch.setattr(
        llm_provider,
        "_fetch",
        lambda config: asyncio.sleep(0, result={
            "provider": "lm_studio", "models": ["loaded-model"], "available": True,
        }),
    )

    with pytest.raises(LlmProviderValidationError) as raised:
        llm_provider.validate_provider_model("lm_studio", None, preflight=True)

    assert raised.value.code == "llm_model_not_configured"
    assert raised.value.status_code == 422


def test_lm_studio_preflight_refreshes_expired_cache(monkeypatch):
    _configs(monkeypatch)
    llm_provider._cache["lm_studio"] = (
        time.monotonic() - 61,
        {"provider": "lm_studio", "models": ["old-model"], "available": True},
    )
    calls = []

    async def fetch(config):
        calls.append(config.name)
        return {"provider": config.name, "models": ["new-model"], "available": True}

    monkeypatch.setattr(llm_provider, "_fetch", fetch)
    result = llm_provider.validate_provider_model("lm_studio", "new-model", preflight=True)

    assert result.model == "new-model"
    assert calls == ["lm_studio"]


def test_lm_studio_preflight_uses_fresh_cache(monkeypatch):
    _configs(monkeypatch)
    llm_provider._cache["lm_studio"] = (
        time.monotonic(),
        {"provider": "lm_studio", "models": ["cached-model"], "available": True},
    )

    async def unexpected_fetch(_config):
        raise AssertionError("fresh preflight cache should not be refreshed")

    monkeypatch.setattr(llm_provider, "_fetch", unexpected_fetch)
    result = llm_provider.validate_provider_model("lm_studio", "cached-model", preflight=True)

    assert result.model == "cached-model"


def test_lm_studio_preflight_does_not_use_stale_provider_list(monkeypatch):
    _configs(monkeypatch)
    llm_provider._cache["lm_studio"] = (
        time.monotonic(),
        {"provider": "lm_studio", "models": ["loaded-model"], "available": True, "stale": True},
    )

    async def unavailable(config):
        return {"provider": config.name, "models": [], "available": False}

    monkeypatch.setattr(llm_provider, "_fetch", unavailable)
    with pytest.raises(LlmProviderValidationError) as raised:
        llm_provider.validate_provider_model("lm_studio", "loaded-model", preflight=True)

    assert raised.value.code == "llm_provider_unavailable"


def test_lm_studio_preflight_fails_closed_inside_running_event_loop(monkeypatch):
    _configs(monkeypatch)
    monkeypatch.setattr(llm_provider.asyncio, "get_running_loop", lambda: MagicMock())

    with pytest.raises(LlmProviderValidationError) as raised:
        llm_provider.validate_provider_model("lm_studio", "requested-model", preflight=True)

    assert raised.value.code == "llm_provider_unavailable"
    assert raised.value.status_code == 503


def test_provider_result_does_not_expose_endpoint_or_exception(monkeypatch):
    _configs(monkeypatch)
    async def failed(_config):
        return {"provider": "ollama", "models": [], "available": False}
    monkeypatch.setattr(llm_provider, "_fetch", failed)
    result = asyncio.run(llm_provider.discover_providers())
    assert "internal" not in repr(result)
    assert "exception" not in repr(result).lower()
    assert set(result["providers"][0]) <= {"provider", "models", "available", "stale", "error_code"}


@pytest.mark.parametrize("error_code", ["timeout", "connection_failed", "invalid_response"])
def test_unavailable_provider_has_safe_error_code(monkeypatch, error_code):
    _configs(monkeypatch)

    async def failed(_config):
        return {"provider": "ollama", "models": [], "available": False, "error_code": error_code,
                "detail": "http://secret.internal/exception"}

    monkeypatch.setattr(llm_provider, "_fetch", failed)
    result = asyncio.run(llm_provider.discover_providers())
    provider = next(item for item in result["providers"] if item["provider"] == "ollama")
    assert provider["error_code"] == error_code
    assert "detail" not in provider
    assert "secret.internal" not in repr(result)


def test_success_cache_and_stale_fallback(monkeypatch):
    _configs(monkeypatch)
    calls = []
    async def fetch(config):
        calls.append(config.name)
        return {"provider": config.name, "models": ["one"], "available": True}
    monkeypatch.setattr(llm_provider, "_fetch", fetch)
    first = asyncio.run(llm_provider.discover_providers())
    second = asyncio.run(llm_provider.discover_providers())
    assert first["providers"][0]["models"] == ["one"]
    assert second["providers"][0]["models"] == ["one"]
    assert calls.count("ollama") == 1

    llm_provider._cache["ollama"] = (time.monotonic() - 61, first["providers"][0])
    async def fail(config):
        calls.append(f"failed:{config.name}")
        return {"provider": config.name, "models": [], "available": False}
    monkeypatch.setattr(llm_provider, "_fetch", fail)
    stale = asyncio.run(llm_provider.discover_providers())
    assert stale["providers"][0]["models"] == ["one"]
    assert stale["providers"][0]["stale"] is True

    # stale fallback is still a failed refresh and must be retried after 10s.
    llm_provider._cache["ollama"] = (time.monotonic() - 11, llm_provider._cache["ollama"][1])
    asyncio.run(llm_provider.discover_providers())
    assert calls.count("failed:ollama") == 2


def test_failure_cache_is_shorter_than_success_cache(monkeypatch):
    _configs(monkeypatch)
    calls = []
    async def fail(config):
        calls.append(config.name)
        return {"provider": config.name, "models": [], "available": False}
    monkeypatch.setattr(llm_provider, "_fetch", fail)
    asyncio.run(llm_provider.discover_providers())
    asyncio.run(llm_provider.discover_providers())
    assert calls.count("ollama") == 1
    llm_provider._cache["ollama"] = (time.monotonic() - 11, llm_provider._cache["ollama"][1])
    asyncio.run(llm_provider.discover_providers())
    assert calls.count("ollama") == 2


def _codex_config(**overrides):
    values = {
        "name": "codex", "base_url": "https://chatgpt.com/backend-api/codex", "model": "gpt-6.1-sol",
        "responses_api": True, "access_token": "access", "refresh_token": "refresh",
    }
    values.update(overrides)
    return ProviderConfig(**values)


def test_codex_discovery_lists_api_models_with_configured_default_first(monkeypatch):
    monkeypatch.setattr(llm_provider, "_list_codex_models", lambda _config: ["gpt-6-luna", "gpt-6.1-sol"])

    result = asyncio.run(llm_provider._fetch(_codex_config()))

    assert result == {
        "provider": "codex", "models": ["gpt-6.1-sol", "gpt-6-luna"], "available": True, "error_code": None,
    }


def test_codex_discovery_keeps_configured_default_when_missing_from_list(monkeypatch):
    monkeypatch.setattr(llm_provider, "_list_codex_models", lambda _config: ["gpt-6-sol"])

    result = asyncio.run(llm_provider._fetch(_codex_config()))

    assert result["models"] == ["gpt-6.1-sol", "gpt-6-sol"]


def test_codex_discovery_falls_back_to_configured_model_on_failure(monkeypatch):
    def raise_error(_config):
        raise RuntimeError("upstream body with secret")

    monkeypatch.setattr(llm_provider, "_list_codex_models", raise_error)
    assert asyncio.run(llm_provider._fetch(_codex_config())) == {
        "provider": "codex", "models": ["gpt-6.1-sol"], "available": True, "error_code": None,
    }

    monkeypatch.setattr(llm_provider, "_list_codex_models", lambda _config: None)
    assert asyncio.run(llm_provider._fetch(_codex_config()))["models"] == ["gpt-6.1-sol"]


def test_codex_discovery_without_access_token_is_unavailable_and_skips_request(monkeypatch):
    def unexpected(_config):
        raise AssertionError("no Codex request without an access token")

    monkeypatch.setattr(llm_provider, "_list_codex_models", unexpected)

    result = asyncio.run(llm_provider._fetch(_codex_config(access_token="")))

    assert result == {
        "provider": "codex", "models": ["gpt-6.1-sol"], "available": False, "error_code": "connection_failed",
    }


def _sglang_settings(monkeypatch, model="muse-glimmer"):
    from app.config import Settings
    s = Settings(
        _env_file=None,
        sglang_base_url="http://sglang.internal:8888",
        sglang_model=model,
        sglang_api_key="sg-key",
    )
    monkeypatch.setattr(llm_provider, "get_settings", lambda: s)


def test_sglang_provider_config_is_non_native_openai_compatible(monkeypatch):
    _sglang_settings(monkeypatch)
    assert "sglang" in llm_provider.PROVIDERS
    config = llm_provider.provider_configs()["sglang"]
    assert config == ProviderConfig("sglang", "http://sglang.internal:8888", "muse-glimmer", False, "sg-key")
    assert config.native is False


def test_sglang_settings_defaults_without_env(monkeypatch):
    from app.config import Settings
    for key in ("SGLANG_BASE_URL", "SGLANG_MODEL", "SGLANG_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert (s.sglang_base_url, s.sglang_model, s.sglang_api_key) == ("http://127.0.0.1:8888", "", "")


@pytest.fixture
def sglang_models_endpoint(monkeypatch):
    def handler(request):
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == "Bearer sg-key"
        return httpx.Response(200, json={"data": [{"id": "muse-glimmer"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        llm_provider.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    llm_provider.clear_provider_cache()
    yield
    llm_provider.clear_provider_cache()


def test_sglang_discovery_and_validation(monkeypatch, sglang_models_endpoint):
    _sglang_settings(monkeypatch)
    result = asyncio.run(llm_provider.discover_providers())
    item = next(p for p in result["providers"] if p["provider"] == "sglang")
    assert item["models"] == ["muse-glimmer"]
    assert item["available"] is True

    llm_provider.clear_provider_cache()
    assert llm_provider.validate_provider_model("sglang", "muse-glimmer").model == "muse-glimmer"
    llm_provider.clear_provider_cache()
    with pytest.raises(ValueError, match="not available"):
        llm_provider.validate_provider_model("sglang", "unknown-model")


def test_sglang_discovered_model_is_selectable_without_configured_default(monkeypatch, sglang_models_endpoint):
    _sglang_settings(monkeypatch, model="")
    assert llm_provider.validate_provider_model("sglang", "muse-glimmer").model == "muse-glimmer"
    llm_provider.clear_provider_cache()
    with pytest.raises(ValueError, match="not available"):
        llm_provider.validate_provider_model("sglang", "unknown-model")
