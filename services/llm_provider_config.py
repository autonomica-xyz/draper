"""LLM provider registry and LiteLLM parameter resolution.

Single source of truth for the four per-project LLM providers (z.ai,
deepseek, minimax, openrouter) routed through LiteLLM. ``resolve_litellm_params``
builds the completion kwargs (model string + api_base) shared by the generator
override path and the dashboard test-connection route.

Per decision D3: default models are z.ai=glm-5.3-flash, deepseek=deepseek-chat,
minimax=MiniMax-Text-01, openrouter=auto. The z.ai default is overridable at
runtime through the ZAI_MODEL environment variable (see ``default_model_for``).

``llm_extra_completion_kwargs`` reads the LLM_EXTRA_BODY environment variable
(a JSON object string) and returns it wrapped as ``{"extra_body": ...}`` for
litellm completion calls. This is how request-body extensions such as z.ai's
``{"thinking": {"type": "disabled"}}`` (disable reasoning so max_tokens is
spent on the answer, not on hidden reasoning tokens) are passed through.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Optional


logger = logging.getLogger(__name__)


# z.ai model selection: the ZAI_MODEL env var overrides the built-in default.
ZAI_MODEL_ENV_VAR = "ZAI_MODEL"
DEFAULT_ZAI_MODEL = "glm-5.3-flash"

# Extra completion kwargs (JSON object) merged into every litellm completion call.
LLM_EXTRA_BODY_ENV_VAR = "LLM_EXTRA_BODY"

# z.ai API endpoint: the ZAI_API_BASE env var overrides the built-in default.
ZAI_API_BASE_ENV_VAR = "ZAI_API_BASE"
DEFAULT_ZAI_API_BASE = "https://api.z.ai/api/paas/v4"


LLM_PROVIDERS: Dict[str, Dict[str, Optional[str]]] = {
    "zai": {
        "env_key": "ZAI_API_KEY",
        "model_env_key": ZAI_MODEL_ENV_VAR,
        "default_model": DEFAULT_ZAI_MODEL,
        "litellm_prefix": "openai/",
        "api_base_env_key": ZAI_API_BASE_ENV_VAR,
        "api_base": DEFAULT_ZAI_API_BASE,
    },
    "deepseek": {
        "env_key": "DEEPSEEK_API_KEY",
        "default_model": "deepseek-chat",
        "litellm_prefix": "deepseek/",
        "api_base": None,
    },
    "minimax": {
        "env_key": "MINIMAX_API_KEY",
        "default_model": "MiniMax-Text-01",
        "litellm_prefix": "minimax/",
        "api_base": None,
    },
    "openrouter": {
        "env_key": "OPENROUTER_API_KEY",
        "default_model": "auto",
        "litellm_prefix": "openrouter/",
        "api_base": None,
    },
}


def default_model_for(provider: str) -> Optional[str]:
    """Resolve the effective default model for a provider.

    Providers that declare a ``model_env_key`` (z.ai: ``ZAI_MODEL``) read
    their default from the environment first, so deployments can pin a
    different model without code changes; blank values fall back to the
    registry default. Other providers return their static registry default.

    Raises:
        ValueError: If ``provider`` is not in ``LLM_PROVIDERS``.
    """
    entry = LLM_PROVIDERS.get(provider)
    if entry is None:
        raise ValueError(f"Unknown LLM provider: {provider}")
    env_var = entry.get("model_env_key")
    if env_var:
        env_model = os.getenv(env_var, "").strip()
        if env_model:
            return env_model
    return entry["default_model"]


def llm_extra_completion_kwargs() -> Dict[str, Any]:
    """Build extra litellm completion kwargs from the LLM_EXTRA_BODY env var.

    LLM_EXTRA_BODY holds a JSON object string whose keys are merged into the
    request body sent to the provider (litellm passes ``extra_body`` through
    verbatim). Typical use: ``{"thinking": {"type": "disabled"}}`` for z.ai
    GLM reasoning models that otherwise spend the whole max_tokens budget on
    hidden reasoning and return an empty ``message.content``.

    Returns:
        ``{"extra_body": <parsed dict>}`` when set to a valid JSON object;
        ``{}`` when unset/blank, invalid JSON, or not a JSON object (a warning
        is logged for the invalid cases).
    """
    raw = os.getenv(LLM_EXTRA_BODY_ENV_VAR, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "%s is set but is not valid JSON (%s); ignoring it. Value must be a"
            " JSON object string, e.g. '{\"thinking\": {\"type\": \"disabled\"}}'.",
            LLM_EXTRA_BODY_ENV_VAR,
            exc,
        )
        return {}
    if not isinstance(parsed, dict):
        logger.warning(
            "%s must be a JSON object string, got %s; ignoring it.",
            LLM_EXTRA_BODY_ENV_VAR,
            type(parsed).__name__,
        )
        return {}
    return {"extra_body": parsed}


def resolve_litellm_params(
    provider: str, model: Optional[str], api_key: str
) -> Dict[str, str]:
    """Build the LiteLLM completion kwargs for a provider.

    Args:
        provider: One of the keys in ``LLM_PROVIDERS``.
        model: Optional model override; falls back to the provider default.
        api_key: The API key to pass through.

    Returns:
        A dict with ``model`` (litellm_prefix + model) and ``api_key``;
        includes ``api_base`` only when the registry entry defines one
        (env override resolved at call time, so test/runtime changes to
        e.g. ZAI_API_BASE are honored without re-importing).

    Raises:
        ValueError: If ``provider`` is not in ``LLM_PROVIDERS``.
    """
    entry = LLM_PROVIDERS.get(provider)
    if entry is None:
        raise ValueError(f"Unknown LLM provider: {provider}")
    resolved_model = entry["litellm_prefix"] + (model or default_model_for(provider) or "")
    params: Dict[str, str] = {"model": resolved_model, "api_key": api_key}
    api_base = ""
    api_base_env_key = entry.get("api_base_env_key")
    if api_base_env_key:
        api_base = os.getenv(api_base_env_key, "").strip()
    if not api_base:
        api_base = entry.get("api_base") or ""
    if api_base:
        params["api_base"] = api_base
    return params
