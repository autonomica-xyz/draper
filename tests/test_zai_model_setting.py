"""ZAI_MODEL setting: env-overridable default model for the z.ai provider.

Freezes the single source of truth for z.ai model selection:
- ``services/llm_provider_config.py`` registry default + ``default_model_for()``
- ``resolve_litellm_params`` resolution order (explicit > ZAI_MODEL > default)
- ``generator/zai_content_generator.py`` uses the same setting (no hard-coded model)
- the dashboard llm-config display route honors the env-overridden default
"""

from __future__ import annotations

import pytest

from services.llm_provider_config import (
    DEFAULT_ZAI_MODEL,
    LLM_PROVIDERS,
    ZAI_MODEL_ENV_VAR,
    default_model_for,
    resolve_litellm_params,
)


class TestDefaultModelFor:
    def test_builtin_default_is_glm_5_3_flash(self, monkeypatch):
        monkeypatch.delenv(ZAI_MODEL_ENV_VAR, raising=False)
        assert DEFAULT_ZAI_MODEL == "glm-5.3-flash"
        assert LLM_PROVIDERS["zai"]["default_model"] == "glm-5.3-flash"
        assert default_model_for("zai") == "glm-5.3-flash"

    def test_env_var_overrides_default(self, monkeypatch):
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "glm-4.7")
        assert default_model_for("zai") == "glm-4.7"

    def test_blank_env_value_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "   ")
        assert default_model_for("zai") == "glm-5.3-flash"

    def test_other_providers_ignore_zai_model_env(self, monkeypatch):
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "glm-4.7")
        assert default_model_for("deepseek") == "deepseek-chat"
        assert default_model_for("minimax") == "MiniMax-Text-01"
        assert default_model_for("openrouter") == "auto"

    def test_unknown_provider_raises_value_error(self):
        with pytest.raises(ValueError):
            default_model_for("not-a-provider")


class TestResolveOrder:
    def test_none_model_uses_builtin_default(self, monkeypatch):
        monkeypatch.delenv(ZAI_MODEL_ENV_VAR, raising=False)
        params = resolve_litellm_params("zai", None, "key")
        assert params["model"] == "openai/glm-5.3-flash"
        assert params["api_base"] == "https://api.z.ai/api/paas/v4"

    def test_none_model_uses_env_default(self, monkeypatch):
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "glm-4.7")
        params = resolve_litellm_params("zai", None, "key")
        assert params["model"] == "openai/glm-4.7"

    def test_explicit_model_beats_env_default(self, monkeypatch):
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "glm-4.7")
        params = resolve_litellm_params("zai", "glm-5.3-air", "key")
        assert params["model"] == "openai/glm-5.3-air"


class TestZAIContentGeneratorModel:
    """The generator must not hard-code a GLM model; it reads ZAI_MODEL."""

    @staticmethod
    def _make_generator():
        from generator.zai_content_generator import ZAIContentGenerator

        return ZAIContentGenerator()

    def test_generator_uses_builtin_default(self, monkeypatch):
        monkeypatch.setenv("ZAI_API_KEY", "test-key")
        monkeypatch.delenv(ZAI_MODEL_ENV_VAR, raising=False)
        assert self._make_generator().model == "glm-5.3-flash"

    def test_generator_uses_env_override(self, monkeypatch):
        monkeypatch.setenv("ZAI_API_KEY", "test-key")
        monkeypatch.setenv(ZAI_MODEL_ENV_VAR, "glm-4.7")
        assert self._make_generator().model == "glm-4.7"


class TestDashboardConfigRouteDefault:
    async def test_get_llm_config_reports_env_overridden_default(self, monkeypatch):
        from types import SimpleNamespace

        from dashboard.routes.llm_config import get_llm_config
        from services.secrets import ProjectSecretService

        secret_service = ProjectSecretService(
            project_manager=SimpleNamespace(get_project_secrets=lambda pid: {})
        )

        monkeypatch.setenv("ZAI_MODEL", "glm-4.7")
        result = await get_llm_config("proj-1", request=None, secret_service=secret_service)
        assert result["providers"]["zai"]["model"] == "glm-4.7"
