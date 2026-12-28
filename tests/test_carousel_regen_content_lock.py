"""Regression tests for carousel regeneration topic lock.

Regression: a review with on-topic content but an empty
``post_data.topic`` was sent through needs-work carousel regeneration; the
slides came back as unrelated BTS engagement bait. Root cause:
``IdeaLabService._build_structured_carousel`` called
``LLMContentGenerator.generate_carousel_copy`` without the review's content,
so with empty topic/title the prompt fell back to a generic
"themes from the brand guidelines" topic filtered only by the pillar.

Contract under test:
1. ``generate_carousel_copy`` accepts an authoritative ``content`` argument;
   when set, the prompt embeds the source text with a do-not-invent rule and
   the result is tagged ``content_locked=True``.
2. Without ``content``, the legacy behavior (topic/pillar fallback) is
   unchanged and ``content_locked`` is False.
3. ``_build_structured_carousel`` passes the review content through.
4. The full ``generate_carousel_for_review`` path locks slides to the review
   record's content even when topic and title are empty.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

import pytest

from data.sqlite_store import SQLiteStore
from services.idea_lab import IdeaLabService

REVIEW_CONTENT = (
    "Unit tests vs integration tests: why fast unit tests "
    "and slower integration tests catch different failures at acme.example."
)


@pytest.fixture
def store(tmp_path) -> SQLiteStore:
    return SQLiteStore(data_dir=str(tmp_path), migrate=False)


@pytest.fixture
def service(store: SQLiteStore) -> IdeaLabService:
    return IdeaLabService(store)


@pytest.fixture(autouse=True)
def _stub_llm_keys(monkeypatch):
    """Stub LLM API keys so LLMContentGenerator construction succeeds offline.

    CI has no real keys; without these the constructor raises before the
    per-test ``_call_llm`` / ``generate_carousel_copy`` monkeypatches apply.
    All LLM/Gamma entry points are faked in the tests, so no network calls
    ever happen.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")


def _canned_slides_result() -> Dict[str, Any]:
    return {
        "archetype": "framework",
        "hook_type": "question",
        "slides": [
            {"slide": 1, "type": "cover", "headline": "Unit vs integration", "body": "", "visual_hint": "split panel"},
            {"slide": 2, "type": "content", "headline": "Two safety nets", "body": "Two different guarantees.", "visual_hint": "net icon"},
            {"slide": 3, "type": "cta", "headline": "Read the breakdown", "body": "Full post on acme.example.", "visual_hint": "arrow"},
        ],
    }


# ===========================================================================
# 1. generate_carousel_copy: source-content locking
# ===========================================================================


class TestGenerateCarouselCopyContentLock:
    def _capture_llm(self, monkeypatch, response: str):
        from generator.llm_content_generator import LLMContentGenerator

        captured: Dict[str, Any] = {}

        def fake_call_llm(self, prompt: str, max_tokens: int = 1000, **kwargs):
            captured["prompt"] = prompt
            captured["max_tokens"] = max_tokens
            return response

        monkeypatch.setattr(LLMContentGenerator, "_call_llm", fake_call_llm)
        return captured

    def test_content_embeds_source_and_lock_rule(self, monkeypatch):
        captured = self._capture_llm(monkeypatch, '{"archetype": "framework", "slides": []}')

        from generator.llm_content_generator import LLMContentGenerator

        generator = LLMContentGenerator()
        result = generator.generate_carousel_copy(
            topic=None,
            pillar="behind_the_scenes",
            num_slides=3,
            content=REVIEW_CONTENT,
        )

        prompt = captured["prompt"]
        assert "SOURCE CONTENT" in prompt
        assert REVIEW_CONTENT in prompt
        assert "Do not invent" in prompt
        assert "LOCKED SUBJECT" in prompt
        # Topic is derived from the review content — never the brand default.
        assert "themes from the brand guidelines and content plan" not in prompt
        assert "unit tests" in prompt.lower()
        assert result["content_locked"] is True
        assert "unit tests" in result["topic"].lower()

    def test_explicit_topic_survives_alongside_content(self, monkeypatch):
        captured = self._capture_llm(monkeypatch, '{"archetype": "framework", "slides": []}')

        from generator.llm_content_generator import LLMContentGenerator

        generator = LLMContentGenerator()
        result = generator.generate_carousel_copy(
            topic="test pyramids",
            pillar="educational",
            num_slides=3,
            content=REVIEW_CONTENT,
        )

        assert "TOPIC: test pyramids" in captured["prompt"]
        assert "SOURCE CONTENT" in captured["prompt"]
        assert result["content_locked"] is True

    def test_no_content_keeps_legacy_fallback(self, monkeypatch):
        captured = self._capture_llm(monkeypatch, '{"archetype": "framework", "slides": []}')

        from generator.llm_content_generator import LLMContentGenerator

        generator = LLMContentGenerator()
        result = generator.generate_carousel_copy(
            topic=None,
            pillar="behind_the_scenes",
            num_slides=3,
        )

        prompt = captured["prompt"]
        assert "SOURCE CONTENT" not in prompt
        # Legacy generic fallback (non-Draper project) is preserved.
        assert "themes from the brand guidelines and content plan" in prompt
        assert result["content_locked"] is False

    def test_blank_content_treated_as_absent(self, monkeypatch):
        captured = self._capture_llm(monkeypatch, '{"archetype": "framework", "slides": []}')

        from generator.llm_content_generator import LLMContentGenerator

        generator = LLMContentGenerator()
        result = generator.generate_carousel_copy(
            topic=None,
            pillar="behind_the_scenes",
            num_slides=3,
            content="   \n  ",
        )

        assert "SOURCE CONTENT" not in captured["prompt"]
        assert result["content_locked"] is False


# ===========================================================================
# 2. _build_structured_carousel passes review content through
# ===========================================================================


class TestBuildStructuredCarouselPassesContent:
    def test_content_forwarded_to_generator(
        self, service: IdeaLabService, monkeypatch
    ):
        from generator import llm_content_generator as gen_module

        captured: Dict[str, Any] = {}

        def fake_generate_carousel_copy(self, **kwargs):
            captured.update(kwargs)
            return _canned_slides_result()

        monkeypatch.setattr(
            gen_module.LLMContentGenerator,
            "generate_carousel_copy",
            fake_generate_carousel_copy,
        )

        slides, archetype = service._build_structured_carousel(
            content=REVIEW_CONTENT,
            title="",
            pillar="behind_the_scenes",
            topic="",  # empty, as in the original bug
            num_slides=3,
        )

        assert slides and archetype == "framework"
        assert captured["content"] == REVIEW_CONTENT

    def test_generator_failure_still_uses_review_content_fallback(
        self, service: IdeaLabService, monkeypatch
    ):
        """If structured generation blows up, the raw-split fallback must
        still build cards from the review's content, not from a new topic."""
        from generator import llm_content_generator as gen_module

        def boom(self, **kwargs):
            raise RuntimeError("LLM down")

        monkeypatch.setattr(
            gen_module.LLMContentGenerator,
            "generate_carousel_copy",
            boom,
        )

        carousel_input = service._build_carousel_input(REVIEW_CONTENT, title="")
        assert REVIEW_CONTENT in carousel_input


# ===========================================================================
# 3. Full generate_carousel_for_review path
# ===========================================================================


class TestGenerateCarouselForReviewLocksToReview:
    def _save_review(self, store: SQLiteStore, topic: str = "") -> str:
        review_id = "review_carousel_1"
        store.save_review_record(
            {
                "review_id": review_id,
                "project_id": "acme-labs-b2c3d4e5",
                "status": "needs_work",
                "channel": "dashboard",
                "post_data": {
                    "platform": "linkedin",
                    "content": REVIEW_CONTENT,
                    "topic": topic,
                    "pillar": "behind_the_scenes",
                    "content_type": "carousel",
                },
                "feedback": None,
            }
        )
        return review_id

    def test_regen_locks_to_review_content(
        self, store: SQLiteStore, service: IdeaLabService, monkeypatch
    ):
        review_id = self._save_review(store, topic="")

        # Capture what the structured generator receives.
        captured_kwargs: Dict[str, Any] = {}

        def fake_generate_carousel_copy(self, **kwargs):
            captured_kwargs.update(kwargs)
            return _canned_slides_result()

        from generator import llm_content_generator as gen_module

        monkeypatch.setattr(
            gen_module.LLMContentGenerator,
            "generate_carousel_copy",
            fake_generate_carousel_copy,
        )

        # Capture what Gamma receives (input text must be review-derived).
        captured_gamma: Dict[str, Any] = {}

        class FakeGamma:
            def __init__(self, api_key: Optional[str] = None):
                pass

            def is_configured(self) -> bool:
                return True

            async def generate_carousel(self, **kwargs):
                captured_gamma.update(kwargs)
                return {
                    "success": True,
                    "gamma_url": "https://gamma.app/docs/fake",
                    "export_url": "https://gamma.app/docs/fake.pdf",
                    "generation_id": "gen-1",
                    "error": None,
                }

        import integrations.gamma_api as gamma_module

        monkeypatch.setattr(gamma_module, "GammaAPIClient", FakeGamma)

        result = asyncio.run(service.generate_carousel_for_review(review_id=review_id))

        assert result["success"] is True
        # The bug: slides were generated from the pillar instead of the post.
        assert captured_kwargs.get("content") == REVIEW_CONTENT
        # Structured path: Gamma input is derived from the generated slides.
        assert "Unit vs integration" in captured_gamma["content"]

        # Media entry records the lock for observability.
        record = store.get_review_record(review_id)
        media_entries = [m for m in record.get("media", []) if m.get("type") == "carousel"]
        assert media_entries, "carousel media entry should be attached"
        assert media_entries[0]["slides"], "structured slides should be stored"

    def test_regen_fallback_keeps_review_content_in_gamma_input(
        self, store: SQLiteStore, service: IdeaLabService, monkeypatch
    ):
        """When structured generation fails, the raw-split fallback must send
        the review's own text to Gamma (not a pillar-derived topic)."""
        review_id = self._save_review(store, topic="")

        from generator import llm_content_generator as gen_module

        def boom(self, **kwargs):
            raise RuntimeError("LLM down")

        monkeypatch.setattr(
            gen_module.LLMContentGenerator,
            "generate_carousel_copy",
            boom,
        )

        captured_gamma: Dict[str, Any] = {}

        class FakeGamma:
            def __init__(self, api_key: Optional[str] = None):
                pass

            def is_configured(self) -> bool:
                return True

            async def generate_carousel(self, **kwargs):
                captured_gamma.update(kwargs)
                return {
                    "success": True,
                    "gamma_url": "https://gamma.app/docs/fake",
                    "export_url": "https://gamma.app/docs/fake.pdf",
                    "generation_id": "gen-1",
                    "error": None,
                }

        import integrations.gamma_api as gamma_module

        monkeypatch.setattr(gamma_module, "GammaAPIClient", FakeGamma)

        result = asyncio.run(service.generate_carousel_for_review(review_id=review_id))

        assert result["success"] is True
        assert REVIEW_CONTENT in captured_gamma["content"]
