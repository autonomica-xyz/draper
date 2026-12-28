"""Incident fix: LLM_EXTRA_BODY plumbing and empty-content guard.

Covers the z.ai GLM reasoning-model incident where the model spent the whole
max_tokens budget on hidden reasoning and returned ``message.content == ""``,
so Draper silently saved empty drafts:

- ``llm_extra_completion_kwargs`` (LLM_EXTRA_BODY unset / valid / invalid)
- ``ZAI_API_BASE`` override in ``resolve_litellm_params``
- ``IdeaLabService._call_llm_for_enrichment`` passes ``extra_body`` to
  ``litellm.completion`` and raises ``ValueError`` on empty content
- ``LLMContentGenerator._call_llm`` (override + default paths) merges
  ``extra_body`` and raises ``ValueError`` on empty content
"""

from __future__ import annotations

import logging

import pytest

import generator.llm_content_generator as generator_mod
import services.idea_lab as idea_lab_mod
from generator.llm_content_generator import LLMContentGenerator
from services.idea_lab import IdeaLabService
from services.llm_provider_config import (
    LLM_EXTRA_BODY_ENV_VAR,
    ZAI_API_BASE_ENV_VAR,
    llm_extra_completion_kwargs,
    resolve_litellm_params,
)


class _FakeResponse:
    """Minimal litellm completion response double."""

    def __init__(self, content):
        inner = type("Message", (), {"content": content})()
        choice = type("Choice", (), {"message": inner})()
        self.choices = [choice]


# ---------------------------------------------------------------------------
# llm_extra_completion_kwargs
# ---------------------------------------------------------------------------


class TestLlmExtraCompletionKwargs:
    def test_unset_returns_empty_dict(self, monkeypatch):
        monkeypatch.delenv(LLM_EXTRA_BODY_ENV_VAR, raising=False)
        assert llm_extra_completion_kwargs() == {}

    def test_blank_returns_empty_dict(self, monkeypatch):
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, "   ")
        assert llm_extra_completion_kwargs() == {}

    def test_valid_json_object_returns_extra_body(self, monkeypatch):
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, '{"thinking": {"type": "disabled"}}')
        assert llm_extra_completion_kwargs() == {
            "extra_body": {"thinking": {"type": "disabled"}}
        }

    def test_invalid_json_returns_empty_dict_and_warns(self, monkeypatch, caplog):
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, "{not json")
        with caplog.at_level(logging.WARNING):
            assert llm_extra_completion_kwargs() == {}
        assert any(LLM_EXTRA_BODY_ENV_VAR in r.message for r in caplog.records)

    def test_valid_json_non_object_returns_empty_dict(self, monkeypatch):
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, '["thinking"]')
        assert llm_extra_completion_kwargs() == {}


# ---------------------------------------------------------------------------
# ZAI_API_BASE override
# ---------------------------------------------------------------------------


class TestZaiApiBaseOverride:
    def test_default_uses_registry_api_base(self, monkeypatch):
        monkeypatch.delenv(ZAI_API_BASE_ENV_VAR, raising=False)
        params = resolve_litellm_params("zai", "glm-5.3", "key")
        assert params["api_base"] == "https://api.z.ai/api/paas/v4"

    def test_env_var_overrides_api_base(self, monkeypatch):
        monkeypatch.setenv(ZAI_API_BASE_ENV_VAR, "https://proxy.example.com/v1")
        params = resolve_litellm_params("zai", "glm-5.3", "key")
        assert params["api_base"] == "https://proxy.example.com/v1"

    def test_blank_env_var_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(ZAI_API_BASE_ENV_VAR, "  ")
        params = resolve_litellm_params("zai", "glm-5.3", "key")
        assert params["api_base"] == "https://api.z.ai/api/paas/v4"


# ---------------------------------------------------------------------------
# IdeaLabService._call_llm_for_enrichment
# ---------------------------------------------------------------------------


class TestCallLlmForEnrichment:
    @staticmethod
    def _service() -> IdeaLabService:
        # _call_llm_for_enrichment touches no instance state; skip __init__.
        return IdeaLabService.__new__(IdeaLabService)

    def test_passes_extra_body_to_litellm_completion(self, monkeypatch):
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _FakeResponse("key points")

        monkeypatch.setattr(idea_lab_mod.litellm, "completion", fake_completion)
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, '{"thinking": {"type": "disabled"}}')

        result = self._service()._call_llm_for_enrichment.__wrapped__(
            self._service(), "prompt"
        )
        assert result == "key points"
        assert captured["extra_body"] == {"thinking": {"type": "disabled"}}

    def test_no_extra_body_key_when_env_unset(self, monkeypatch):
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _FakeResponse("key points")

        monkeypatch.setattr(idea_lab_mod.litellm, "completion", fake_completion)
        monkeypatch.delenv(LLM_EXTRA_BODY_ENV_VAR, raising=False)

        self._service()._call_llm_for_enrichment.__wrapped__(self._service(), "prompt")
        assert "extra_body" not in captured

    def test_empty_content_raises_value_error(self, monkeypatch):
        monkeypatch.setattr(
            idea_lab_mod.litellm, "completion", lambda **kwargs: _FakeResponse("")
        )
        # Call the undecorated function to bypass tenacity waits.
        with pytest.raises(ValueError, match="empty content"):
            IdeaLabService._call_llm_for_enrichment.__wrapped__(
                self._service(), "prompt"
            )

    def test_none_content_raises_value_error(self, monkeypatch):
        monkeypatch.setattr(
            idea_lab_mod.litellm, "completion", lambda **kwargs: _FakeResponse(None)
        )
        with pytest.raises(ValueError, match="empty content"):
            IdeaLabService._call_llm_for_enrichment.__wrapped__(
                self._service(), "prompt"
            )

    def test_whitespace_content_raises_value_error(self, monkeypatch):
        monkeypatch.setattr(
            idea_lab_mod.litellm, "completion", lambda **kwargs: _FakeResponse("  \n ")
        )
        with pytest.raises(ValueError, match="empty content"):
            IdeaLabService._call_llm_for_enrichment.__wrapped__(
                self._service(), "prompt"
            )


# ---------------------------------------------------------------------------
# LLMContentGenerator._call_llm
# ---------------------------------------------------------------------------


class TestGeneratorCallLlm:
    @staticmethod
    def _generator(llm_override=None) -> LLMContentGenerator:
        gen = LLMContentGenerator.__new__(LLMContentGenerator)
        gen.llm_override = llm_override
        gen.total_tokens_used = 0
        gen.total_cost = 0.0
        gen.api_call_count = 0
        gen.project = None
        return gen

    @staticmethod
    def _patch_tracker(monkeypatch, gen):
        monkeypatch.setattr(gen, "_track_llm_cost", lambda resp: None)
        monkeypatch.setattr(gen, "_track_llm_error", lambda err: None)

    def test_override_path_merges_extra_body(self, monkeypatch):
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _FakeResponse("generated")

        monkeypatch.setattr(generator_mod, "completion", fake_completion)
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, '{"thinking": {"type": "disabled"}}')

        gen = self._generator(
            llm_override={
                "model": "openai/glm-5.3",
                "api_key": "sk-test",
                "api_base": "https://api.z.ai/api/paas/v4",
            }
        )
        self._patch_tracker(monkeypatch, gen)

        result = LLMContentGenerator._call_llm.__wrapped__(gen, "prompt")
        assert result == "generated"
        assert captured["extra_body"] == {"thinking": {"type": "disabled"}}

    def test_default_path_merges_extra_body(self, monkeypatch):
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _FakeResponse("generated")

        monkeypatch.setattr(generator_mod, "completion", fake_completion)
        monkeypatch.setenv("LLM_MODEL", "openai/glm-5.3")
        monkeypatch.setenv(LLM_EXTRA_BODY_ENV_VAR, '{"thinking": {"type": "disabled"}}')

        gen = self._generator(llm_override=None)
        self._patch_tracker(monkeypatch, gen)

        LLMContentGenerator._call_llm.__wrapped__(gen, "prompt")
        assert captured["model"] == "openai/glm-5.3"
        assert captured["extra_body"] == {"thinking": {"type": "disabled"}}

    def test_no_extra_body_key_when_env_unset(self, monkeypatch):
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _FakeResponse("generated")

        monkeypatch.setattr(generator_mod, "completion", fake_completion)
        monkeypatch.delenv(LLM_EXTRA_BODY_ENV_VAR, raising=False)

        gen = self._generator(llm_override=None)
        self._patch_tracker(monkeypatch, gen)

        LLMContentGenerator._call_llm.__wrapped__(gen, "prompt")
        assert "extra_body" not in captured

    @pytest.mark.parametrize("content", ["", None, "  \n\t "])
    def test_empty_content_raises_value_error(self, monkeypatch, content):
        monkeypatch.setattr(
            generator_mod, "completion", lambda **kwargs: _FakeResponse(content)
        )
        gen = self._generator(llm_override=None)
        self._patch_tracker(monkeypatch, gen)

        with pytest.raises(ValueError, match="empty content"):
            LLMContentGenerator._call_llm.__wrapped__(gen, "prompt")
