"""LLM provider configuration and model discovery.

Credentials and endpoint details are deliberately kept server-side.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings
from app.services.codex_client import CodexClient

PROVIDERS = ("ollama", "lm_studio", "vllm", "sglang", "codex")


@dataclass(frozen=True)
class PipelineLlmSelection:
    """Pipeline各フェーズへ渡すprovider/modelの選択結果。"""

    summarize_provider: str | None
    summarize_model: str | None
    content_provider: str | None
    content_model: str | None
    legacy_common: bool = False


def resolve_pipeline_llm_selection(
    *,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    summarize_provider: str | None = None,
    summarize_model: str | None = None,
    content_provider: str | None = None,
    content_model: str | None = None,
) -> PipelineLlmSelection:
    """Resolve phase-specific LLM settings while preserving common selection.

    Explicit common arguments (and the legacy environment variables) retain the
    old behavior and are applied to both phases unless a phase-specific value is
    supplied. With no legacy override, summary uses a local provider and script
    generation/review use Codex by default.
    """
    settings = get_settings()
    legacy_requested = (
        llm_provider is not None
        or llm_model is not None
        or "LLM_PROVIDER" in os.environ
        or "LLM_MODEL" in os.environ
        or settings.llm_provider != "ollama"
    )
    summarize_override = (
        summarize_provider is not None
        or summarize_model is not None
        or settings.summarize_llm_provider is not None
        or settings.summarize_llm_model is not None
        or "SUMMARIZE_LLM_PROVIDER" in os.environ
        or "SUMMARIZE_LLM_MODEL" in os.environ
    )
    content_override = (
        content_provider is not None
        or content_model is not None
        or (
            settings.content_llm_provider not in (None, "codex")
            or "CONTENT_LLM_PROVIDER" in os.environ
        )
        or settings.content_llm_model is not None
    )
    # Explicit request arguments are the legacy common-selection contract. They
    # must remain authoritative even when the process environment also carries
    # phase-specific defaults (for example, the values in .env.example).
    explicit_common_request = llm_provider is not None or llm_model is not None
    legacy_common = explicit_common_request and not (
        summarize_provider is not None
        or summarize_model is not None
        or content_provider is not None
        or content_model is not None
    )

    if explicit_common_request:
        legacy_provider = llm_provider or os.environ.get("LLM_PROVIDER") or settings.llm_provider
        legacy_model = llm_model or os.environ.get("LLM_MODEL") or None
        default_summarize_provider = legacy_provider
        default_summarize_model = legacy_model
        default_content_provider = legacy_provider
        default_content_model = legacy_model
    elif legacy_requested:
        legacy_provider = llm_provider or os.environ.get("LLM_PROVIDER") or settings.llm_provider
        legacy_model = llm_model or os.environ.get("LLM_MODEL") or None
        default_summarize_provider = (
            settings.summarize_llm_provider if summarize_override and settings.summarize_llm_provider else legacy_provider
        )
        default_summarize_model = (
            settings.summarize_llm_model if summarize_override and settings.summarize_llm_model else legacy_model
        )
        default_content_provider = (
            settings.content_llm_provider if content_override and settings.content_llm_provider else legacy_provider
        )
        default_content_model = (
            settings.content_llm_model if content_override and settings.content_llm_model else legacy_model
        )
    else:
        configured_summary_provider = settings.summarize_llm_provider or settings.summarize_llm_model
        # vLLM is preferred when it is configured; the existing Ollama default
        # keeps local development usable when VLLM_MODEL is not set.
        default_summarize_provider = (
            settings.summarize_llm_provider
            or ("vllm" if configured_summary_provider else settings.llm_provider)
        )
        default_summarize_model = settings.summarize_llm_model or None
        default_content_provider = settings.content_llm_provider or "codex"
        default_content_model = settings.content_llm_model or None

    selected_summarize_provider = summarize_provider or default_summarize_provider
    selected_summarize_model = summarize_model or default_summarize_model
    # `.env.example` keeps the vLLM provider visible for deployments that use
    # it, but leaves its model empty so local setup does not require vLLM.
    # Do not select an unusable vLLM configuration; use the local provider
    # until either VLLM_MODEL or a phase-specific model is configured.
    if (
        selected_summarize_provider == "vllm"
        and not selected_summarize_model
        and not settings.vllm_model
    ):
        selected_summarize_provider = "ollama"

    return PipelineLlmSelection(
        summarize_provider=selected_summarize_provider,
        summarize_model=selected_summarize_model,
        content_provider=content_provider or default_content_provider,
        content_model=content_model or default_content_model,
        legacy_common=legacy_common,
    )


class LlmProviderValidationError(ValueError):
    """A provider selection cannot be used for a new generation request."""

    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    model: str
    native: bool = False
    api_key: str = ""
    responses_api: bool = False
    access_token: str = ""
    refresh_token: str = ""
    api_timeout: float = 600.0
    token_store_path: str = "data/codex_tokens.json"


def provider_configs() -> dict[str, ProviderConfig]:
    s = get_settings()
    return {
        "ollama": ProviderConfig("ollama", s.ollama_base_url, s.ollama_model, True),
        "lm_studio": ProviderConfig("lm_studio", s.lm_studio_base_url, s.lm_studio_model, False, s.lm_studio_api_key),
        "vllm": ProviderConfig("vllm", s.vllm_base_url, s.vllm_model, False, s.vllm_api_key),
        "sglang": ProviderConfig("sglang", s.sglang_base_url, s.sglang_model, False, s.sglang_api_key),
        "codex": ProviderConfig(
            "codex",
            s.codex_base_url,
            s.codex_model,
            responses_api=True,
            access_token=s.codex_access_token,
            refresh_token=s.codex_refresh_token,
            api_timeout=s.codex_api_timeout,
            token_store_path=s.codex_token_store_path,
        ),
    }


def validate_provider_model(
    provider: str | None,
    model: str | None,
    *,
    preflight: bool = False,
) -> ProviderConfig:
    """Resolve a provider/model, optionally checking LM Studio before use."""
    name = provider or get_settings().llm_provider
    config = provider_configs().get(name)
    if config is None:
        raise ValueError("unsupported llm provider")
    selected = model or config.model

    # LM Studio reports loaded models through /v1/models. Validate the
    # configured default as well as request overrides before reserving an
    # episode, otherwise a missing model is only noticed by the background
    # generation pipeline.
    if name == "lm_studio" and preflight:
        discovery = _discover_for_validation(config)
        if not discovery.get("available"):
            raise LlmProviderValidationError(
                "llm_provider_unavailable",
                "LM Studioに接続できません。LM Studioのサーバー起動状態を確認してください。",
                503,
            )
        discovered = discovery.get("models", [])
        if not isinstance(discovered, list):
            discovered = []
        if not discovered:
            raise LlmProviderValidationError(
                "llm_model_not_loaded",
                "LM Studioにモデルがロードされていません。モデルをロードしてから再試行してください。",
                422,
            )
        if not selected:
            raise LlmProviderValidationError(
                "llm_model_not_configured",
                "LM Studioで使用するモデルが指定されていません。モデルを選択してください。",
                422,
            )
        if selected not in discovered:
            raise LlmProviderValidationError(
                "llm_model_not_found",
                "指定したLM Studioモデルが利用可能なモデル一覧にありません。モデルを選択し直してください。",
                422,
            )
        return ProviderConfig(config.name, config.base_url, selected, config.native, config.api_key)

    if not selected:
        raise ValueError("llm model is not configured")
    # Codex exposes the Responses API but not the OpenAI-compatible
    # /v1/models endpoint. Model overrides are therefore accepted without
    # discovery, just like the configured default.
    if config.responses_api:
        return ProviderConfig(
            config.name,
            config.base_url,
            selected,
            config.native,
            config.api_key,
            config.responses_api,
            config.access_token,
            config.refresh_token,
            config.api_timeout,
            config.token_store_path,
        )
    # A configured default is an explicit server-side allow-list entry. For a
    # request override, require a successful discovery result (or a recent
    # successful result kept for stale operation) before accepting it.
    if selected != config.model:
        now = time.monotonic()
        cached = _cache.get(name)
        discovered = cached[1].get("models", []) if cached and cached[1].get("available") else []
        if not discovered and name in _last_success and now - _last_success[name][0] < 600:
            discovered = _last_success[name][1].get("models", [])
        if selected not in discovered:
            if cached is None or (not cached[1].get("available") and name not in _last_success):
                try:
                    fetched = asyncio.run(_fetch(config))
                except RuntimeError:
                    fetched = {"available": False, "models": []}
                _cache[name] = (now, fetched)
                if fetched.get("available"):
                    _last_success[name] = (now, fetched)
                    discovered = fetched.get("models", [])
            if selected not in discovered:
                raise ValueError("model is not available for provider")
    return ProviderConfig(config.name, config.base_url, selected, config.native, config.api_key)


def _discover_for_validation(config: ProviderConfig) -> dict[str, Any]:
    """Return a short-lived discovery result for a generation preflight."""
    now = time.monotonic()
    cached = _cache.get(config.name)
    cache_ttl = 60 if cached and cached[1].get("available") and not cached[1].get("stale") else 10
    if cached and not cached[1].get("stale") and now - cached[0] < cache_ttl:
        return cached[1]

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        fetched = asyncio.run(_fetch(config))
    else:
        # validate_provider_model is normally called from a synchronous
        # endpoint/thread. If an event loop is already running, fail closed so
        # generation cannot start without a successful preflight.
        fetched = {
            "provider": config.name,
            "models": [],
            "available": False,
            "error_code": "connection_failed",
        }
    _cache[config.name] = (now, fetched)
    if fetched.get("available"):
        _last_success[config.name] = (now, fetched)
    return fetched


def _timeout() -> httpx.Timeout:
    s = get_settings()
    return httpx.Timeout(s.llm_response_timeout, connect=s.llm_connect_timeout)


def _list_codex_models(config: ProviderConfig) -> list[str] | None:
    with CodexClient(
        config.base_url,
        config.model,
        config.access_token,
        config.refresh_token,
        config.api_timeout,
        config.token_store_path,
    ) as client:
        return client.list_model_slugs(_timeout())


async def _fetch_codex(config: ProviderConfig) -> dict[str, Any]:
    """Codexはアカウントで利用可能なモデル一覧を返す。取得に失敗した場合は設定済みモデルのみを返す。"""
    fallback = {
        "provider": config.name,
        "models": [config.model] if config.model else [],
        "available": bool(config.access_token and config.model),
        "error_code": "connection_failed" if not config.access_token else None,
    }
    if not config.access_token:
        return fallback
    # CodexClientは同期I/O（トークンストアのflock、refresh、HTTP）を含むためスレッドへ逃がす。
    try:
        slugs = await asyncio.to_thread(_list_codex_models, config)
    except Exception:
        slugs = None
    if not slugs:
        return fallback
    if not config.model:
        return {**fallback, "models": slugs}
    # 設定済みデフォルトは先頭に残す（フロントは切り替え時に models[0] を選ぶため）。
    return {**fallback, "models": [config.model] + [slug for slug in slugs if slug != config.model]}


async def _fetch(config: ProviderConfig) -> dict[str, Any]:
    try:
        if config.responses_api:
            return await _fetch_codex(config)
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        async with httpx.AsyncClient(base_url=config.base_url.rstrip("/"), timeout=_timeout(), headers=headers) as client:
            if config.native:
                response = await client.get("/api/tags")
                response.raise_for_status()
                models = [m.get("name") for m in response.json().get("models", []) if m.get("name")]
            else:
                response = await client.get("/v1/models")
                response.raise_for_status()
                models = [m.get("id") for m in response.json().get("data", []) if m.get("id")]
            return {"provider": config.name, "models": models, "available": True}
    except httpx.TimeoutException:
        return {"provider": config.name, "models": [], "available": False, "error_code": "timeout"}
    except httpx.ConnectError:
        return {"provider": config.name, "models": [], "available": False, "error_code": "connection_failed"}
    except (ValueError, TypeError, KeyError, AttributeError, json.JSONDecodeError):
        return {"provider": config.name, "models": [], "available": False, "error_code": "invalid_response"}
    except httpx.HTTPError:
        return {"provider": config.name, "models": [], "available": False, "error_code": "connection_failed"}
    except Exception:
        return {"provider": config.name, "models": [], "available": False, "error_code": "connection_failed"}


_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_last_success: dict[str, tuple[float, dict[str, Any]]] = {}


async def discover_providers() -> dict[str, Any]:
    now = time.monotonic()
    configs = provider_configs()
    results: list[dict[str, Any]] = []
    pending = []
    for name, config in configs.items():
        cached = _cache.get(name)
        # Successful discovery is cached for 60s; failures only for 10s so a
        # provider recovering from a restart is noticed promptly.
        cache_ttl = 10 if cached and cached[1].get("stale") else (60 if cached and cached[1].get("available") else 10)
        if cached and now - cached[0] < cache_ttl:
            results.append(cached[1])
        else:
            pending.append((name, config))
    fetched = await asyncio.gather(*(_fetch(c) for _, c in pending))
    for result in fetched:
        name = result["provider"]
        _cache[name] = (now, result)
        if result["available"]:
            _last_success[name] = (now, result)
        elif name in _last_success and now - _last_success[name][0] < 600:
            result = {**_last_success[name][1], "stale": True}
            # Keep serving the bounded stale result during the short failure
            # cache window instead of exposing a transient empty response.
            _cache[name] = (now, result)
        results.append(result)
    results.sort(key=lambda item: PROVIDERS.index(item["provider"]))
    # APIレスポンスには固定の状態コードだけを返し、接続先や例外は返さない。
    safe_results: list[dict[str, Any]] = []
    for result in results:
        safe = {
            "provider": result.get("provider"),
            "models": result.get("models", []) if isinstance(result.get("models", []), list) else [],
            "available": bool(result.get("available")),
        }
        if result.get("stale"):
            safe["stale"] = True
        if not safe["available"]:
            error_code = result.get("error_code", "connection_failed")
            safe["error_code"] = error_code if error_code in {"timeout", "connection_failed", "invalid_response"} else "connection_failed"
        else:
            safe.pop("error_code", None)
        safe_results.append(safe)
    return {"providers": safe_results}


def clear_provider_cache() -> None:
    _cache.clear()
    _last_success.clear()
