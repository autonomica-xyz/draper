"""generate_content / auto_fix honor per-project content_plan + quality bans."""

from __future__ import annotations

from types import SimpleNamespace

from learning.auto_fix import AutoFixEngine
from services.content_quality import (
    content_fails_quality_gate,
    founder_voice_guidance,
    resolve_voice_ban_policy,
)
from services.idea_lab import IdeaLabService


BRANDCO = "brandco-c3d4e5f6"
FOUNDER = "acme-founder-a1b2c3d4"
LABS = "acme-labs-b2c3d4e5"

RELAXED = {"ban_founder_voice": False, "ban_brand_drift": False}


class TestSharedVoicePolicy:
    def test_defaults_match_idea_lab(self, tmp_path):
        from data.sqlite_store import SQLiteStore

        store = SQLiteStore(data_dir=str(tmp_path))
        svc = IdeaLabService(store)
        store.set_project_value(LABS, "settings", RELAXED)
        store.set_project_value(FOUNDER, "settings", {**RELAXED, "founder_first_person": True})
        assert resolve_voice_ban_policy() == svc._resolve_voice_ban_policy(BRANDCO)
        assert resolve_voice_ban_policy(RELAXED) == svc._resolve_voice_ban_policy(LABS)
        assert svc._resolve_voice_ban_policy(FOUNDER) == {**RELAXED, "founder_first_person": True}

    def test_non_bool_settings_fall_back_to_strict_defaults(self):
        assert resolve_voice_ban_policy({"ban_founder_voice": "no"}) == resolve_voice_ban_policy()

    def test_ban_wins_over_first_person_guidance(self):
        policy = resolve_voice_ban_policy({"founder_first_person": True})
        assert founder_voice_guidance(policy) == ""


class TestGeneratorPromptInjection:
    def _gen(self, tmp_path, project_id: str, monkeypatch, policy=None):
        from generator.llm_content_generator import LLMContentGenerator

        # Stub key so constructor succeeds offline (same pattern as carousel tests).
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
        project = SimpleNamespace(
            project_id=project_id,
            name=project_id,
            slug=project_id.split("-")[0],
            config=None,
        )
        gen = LLMContentGenerator(strategies_path=str(tmp_path), project=project)
        monkeypatch.setattr(gen, "_voice_ban_policy", lambda: resolve_voice_ban_policy(policy))
        return gen

    def test_default_prompt_keeps_founder_and_drift_bans(self, tmp_path, monkeypatch):
        gen = self._gen(tmp_path, BRANDCO, monkeypatch)
        monkeypatch.setattr(gen, "_load_project_content_plan", lambda: "# Plan\nShip weekly.")
        monkeypatch.setattr(gen, "_load_brand_voice_markdown", lambda: "")
        block = gen._quality_prompt_block()
        assert "CONTENT PLAN" in block
        assert "Ship weekly" in block
        assert "Do NOT use founder / personal voice" in block
        assert "Do NOT drift to a wrong brand" in block
        assert "invent percentages" in block
        assert "privacy-policy" in block

    def test_relaxed_settings_drop_voice_bans(self, tmp_path, monkeypatch):
        gen = self._gen(tmp_path, LABS, monkeypatch, policy=RELAXED)
        monkeypatch.setattr(gen, "_load_project_content_plan", lambda: "# Labs plan")
        monkeypatch.setattr(gen, "_load_brand_voice_markdown", lambda: "")
        block = gen._quality_prompt_block()
        assert "Do NOT use founder / personal voice" not in block
        assert "Do NOT drift to a wrong brand" not in block
        assert "invent percentages" in block
        assert "privacy-policy" in block

    def test_generate_batch_drops_invented_pct(self, tmp_path, monkeypatch):
        gen = self._gen(tmp_path, LABS, monkeypatch, policy=RELAXED)
        monkeypatch.setattr(
            gen,
            "generate_twitter_post",
            lambda **kwargs: {
                "platform": "twitter",
                "topic": "The 47% Difference",
                "content": "We saw a 47% lift overnight.",
                "hook_type": "stat",
            },
        )
        monkeypatch.setattr(
            gen,
            "generate_linkedin_post",
            lambda **kwargs: {
                "platform": "linkedin",
                "topic": "Clean angle",
                "content": "Company voice, no invented metrics.",
                "hook_type": "story",
            },
        )
        calls = {"n": 0}

        def select(platforms):
            calls["n"] += 1
            return "twitter" if calls["n"] == 1 else "linkedin"

        monkeypatch.setattr(gen, "_select_platform", select)
        batch = gen.generate_batch(count=2, platforms=["twitter", "linkedin"])
        assert [p["topic"] for p in batch["posts"]] == ["Clean angle"]


class TestAutoFixPromptBans:
    def test_fix_prompt_includes_hard_bans_and_plan(self):
        engine = AutoFixEngine()
        prompt = engine._build_fix_prompt(
            content="Draft",
            feedback="Fix the hook",
            platform="linkedin",
            content_type="post",
            brand_voice="Be clear.",
            settings=RELAXED,
            content_plan="# Plan\nNo privacy openers.",
        )
        assert "No privacy openers" in prompt
        assert "invent percentages" in prompt
        assert "Do NOT use founder / personal voice" not in prompt
        assert "privacy-policy" in prompt

    def test_default_fix_prompt_keeps_founder_ban(self):
        engine = AutoFixEngine()
        prompt = engine._build_fix_prompt(
            content="Draft",
            feedback="Fix",
            platform="twitter",
            content_type="thread",
            brand_voice="",
            content_plan="",
        )
        assert "Do NOT use founder / personal voice" in prompt
        assert "Do NOT drift to a wrong brand" in prompt


class TestGateSamples:
    def test_first_person_dropped_only_when_banned(self):
        sample = "I found that reviews ate the morning"
        assert (
            content_fails_quality_gate("T", sample, ban_founder_voice=True)
            == "founder_voice:i found"
        )
        assert content_fails_quality_gate("T", sample, ban_founder_voice=False) is None
