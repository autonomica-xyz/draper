"""Fresh-angle recurring mining for the Idea Lab ``mine_ideas`` job.

Pins the behavior that makes the weekday idea-mining timer keep producing
value after every material has already been mined once:

* ``generate_fresh_ideas_for_project`` enriches pending materials first
  (best effort), feeds already-used titles/hooks into the prompt, and
  drops near-duplicate output before persisting.
* ``mine_ideas`` (project path) returns only the freshly created records.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from services.idea_lab import IdeaLabService


def _service(tmp_path):
    from data.sqlite_store import SQLiteStore

    store = SQLiteStore(data_dir=str(tmp_path))
    return IdeaLabService(store)


def _enriched_material(svc, project_id, title="Demo material", text="Some long-form text"):
    return svc.add_source_material(
        project_id=project_id,
        text_content=text,
        title=title,
        metadata={"enrichment_status": "enriched", "key_points": ["point one"]},
    )


class TestParseIdeasJson:
    def test_plain_array(self):
        parsed = IdeaLabService._parse_ideas_json('[{"title": "a"}]')
        assert parsed == [{"title": "a"}]

    def test_fenced_array(self):
        parsed = IdeaLabService._parse_ideas_json('```json\n[{"title": "a"}]\n```')
        assert parsed == [{"title": "a"}]

    def test_array_embedded_in_prose(self):
        parsed = IdeaLabService._parse_ideas_json('Sure! Here you go:\n[{"title": "a"}]\nEnjoy.')
        assert parsed == [{"title": "a"}]

    def test_invalid_returns_none(self):
        assert IdeaLabService._parse_ideas_json("not json at all") is None
        assert IdeaLabService._parse_ideas_json('{"title": "not a list"}') is None


class TestNormalizeAngleText:
    def test_collapses_case_punctuation_and_whitespace(self):
        assert (
            IdeaLabService._normalize_angle_text("  The Two-HOUR Rule -- Is a LIE!! ")
            == "the two hour rule is a lie"
        )


class TestPromptAvoidsUsedAngles:
    def test_prompt_lists_avoided_angles_and_instruction(self, tmp_path):
        svc = _service(tmp_path)
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}

        prompt = svc._build_idea_generation_prompt(
            record, "proj-1", avoid_angles=["Used title one", "used hook two"]
        )

        assert "Angles already used for this project" in prompt
        assert "- Used title one" in prompt
        assert "- used hook two" in prompt
        assert "materially different angle" in prompt

    def test_prompt_without_avoid_list_has_no_section(self, tmp_path):
        svc = _service(tmp_path)
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}

        prompt = svc._build_idea_generation_prompt(record, "proj-1")

        assert "Angles already used" not in prompt


class TestFreshMining:
    def test_creates_only_new_ideas_and_skips_duplicates(self, tmp_path):
        svc = _service(tmp_path)
        material = _enriched_material(svc, "proj-1")
        svc.add_content_idea(project_id="proj-1", title="The Two-HOUR rule is a lie")

        llm_payload = json.dumps(
            [
                {"title": "the two-hour RULE — is a LIE", "hook_angle": "dup"},  # dup title
                {"title": "Brand-new angle on onboarding", "hook_angle": "fresh"},
            ]
        )
        svc._call_llm_for_enrichment = MagicMock(return_value=llm_payload)
        svc.enrich_all_pending = MagicMock()

        created = svc.generate_fresh_ideas_for_project("proj-1", max_ideas=5)

        assert len(created) == 1
        assert created[0]["title"] == "Brand-new angle on onboarding"
        assert created[0]["metadata_json"]["mining_mode"] == "fresh"
        svc.enrich_all_pending.assert_called_once_with(project_id="proj-1")
        # The duplicate was not persisted.
        assert len(svc.store.list_content_idea_records(project_id="proj-1")) == 2

    def test_stops_at_max_ideas(self, tmp_path):
        svc = _service(tmp_path)
        _enriched_material(svc, "proj-1")
        llm_payload = json.dumps(
            [{"title": f"Idea {i}", "hook_angle": f"h{i}"} for i in range(5)]
        )
        svc._call_llm_for_enrichment = MagicMock(return_value=llm_payload)
        svc.enrich_all_pending = MagicMock()

        created = svc.generate_fresh_ideas_for_project("proj-1", max_ideas=2)

        assert [c["title"] for c in created] == ["Idea 0", "Idea 1"]

    def test_prompt_receives_existing_angles(self, tmp_path):
        svc = _service(tmp_path)
        _enriched_material(svc, "proj-1")
        svc.add_content_idea(project_id="proj-1", title="Existing angle")
        svc._call_llm_for_enrichment = MagicMock(return_value="[]")
        svc.enrich_all_pending = MagicMock()

        svc.generate_fresh_ideas_for_project("proj-1", max_ideas=5)

        prompt = svc._call_llm_for_enrichment.call_args[0][0]
        assert "Existing angle" in prompt

    def test_skips_unenriched_materials(self, tmp_path):
        svc = _service(tmp_path)
        svc.add_source_material(
            project_id="proj-1", text_content="raw", metadata={"enrichment_status": "pending"}
        )
        svc.enrich_all_pending = MagicMock()
        svc._call_llm_for_enrichment = MagicMock()

        assert svc.generate_fresh_ideas_for_project("proj-1") == []
        svc._call_llm_for_enrichment.assert_not_called()

    def test_tolerates_enrichment_failure(self, tmp_path):
        svc = _service(tmp_path)
        _enriched_material(svc, "proj-1")
        svc.enrich_all_pending = MagicMock(side_effect=RuntimeError("boom"))
        svc._call_llm_for_enrichment = MagicMock(
            return_value=json.dumps([{"title": "Still works", "hook_angle": "h"}])
        )

        created = svc.generate_fresh_ideas_for_project("proj-1", max_ideas=5)

        assert len(created) == 1

    def test_tolerates_llm_failure_per_material(self, tmp_path):
        svc = _service(tmp_path)
        _enriched_material(svc, "proj-1")
        svc.enrich_all_pending = MagicMock()
        svc._call_llm_for_enrichment = MagicMock(side_effect=RuntimeError("llm down"))

        assert svc.generate_fresh_ideas_for_project("proj-1") == []


class TestMineIdeasUsesFreshPath:
    def test_project_path_returns_freshly_created_only(self, tmp_path):
        svc = _service(tmp_path)
        material = _enriched_material(svc, "proj-1")
        svc.add_content_idea(project_id="proj-1", title="Old idea")
        svc._call_llm_for_enrichment = MagicMock(
            return_value=json.dumps([{"title": "New idea", "hook_angle": "h"}])
        )
        svc.enrich_all_pending = MagicMock()

        result = svc.mine_ideas(project_id="proj-1", max_ideas=5)

        assert [r["title"] for r in result] == ["New idea"]
        assert result[0]["source_material_ids"] == [material["material_id"]]


class TestPromptHardening:
    def test_prompt_includes_hard_bans(self, tmp_path):
        svc = _service(tmp_path)
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "proj-1")
        assert "HARD BANS" in prompt
        assert "invent" in prompt.lower() or "percentages" in prompt.lower()
        assert "risk-free" in prompt.lower()
        assert "founder" in prompt.lower() or "I/my" in prompt

    def test_prompt_includes_content_plan_slice(self, tmp_path):
        svc = _service(tmp_path)
        plan_dir = tmp_path / "projects" / "proj-1"
        plan_dir.mkdir(parents=True)
        (plan_dir / "content_plan.md").write_text(
            "# Plan\nTopic mix: release notes, onboarding docs\n", encoding="utf-8"
        )
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "proj-1")
        assert "Content plan / topic mix" in prompt
        assert "release notes" in prompt

    def test_prompt_includes_learned_bans_section(self, tmp_path):
        svc = _service(tmp_path)
        voice_dir = tmp_path / "projects" / "proj-1"
        voice_dir.mkdir(parents=True)
        (voice_dir / "brand_voice.md").write_text(
            "# Voice\nCompany only.\n\n"
            "## Learned from review feedback (auto)\n\n"
            "### Learned bans (high-frequency negative tags)\n\n"
            "- **invented_metrics** (×4): Never invent metrics\n\n"
            "<!-- /learned-from-review-feedback -->\n",
            encoding="utf-8",
        )
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "proj-1")
        assert "Learned bans (must obey" in prompt
        assert "invented_metrics" in prompt


class TestPerProjectVoiceBans:
    """Voice bans default to strict and are relaxed per project via settings."""

    RELAXED = {"ban_founder_voice": False, "ban_brand_drift": False}

    def test_policy_is_strict_by_default(self, tmp_path):
        svc = _service(tmp_path)
        assert svc._resolve_voice_ban_policy("brandco-c3d4e5f6") == {
            "ban_founder_voice": True,
            "ban_brand_drift": True,
            "founder_first_person": False,
        }

    def test_policy_honors_explicit_settings(self, tmp_path):
        svc = _service(tmp_path)
        svc.store.set_project_value("acme-a1b2c3d4", "settings", {"ban_founder_voice": False})
        policy = svc._resolve_voice_ban_policy("acme-a1b2c3d4")
        assert policy["ban_founder_voice"] is False
        assert policy["ban_brand_drift"] is True

    def test_default_prompt_keeps_founder_and_drift_bans(self, tmp_path):
        svc = _service(tmp_path)
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "brandco-c3d4e5f6")
        assert "Do NOT use founder / personal voice" in prompt
        assert "Do NOT drift to a wrong brand" in prompt
        assert "invent percentages" in prompt
        assert "risk-free" in prompt

    def test_founder_settings_drop_bans_and_request_first_person(self, tmp_path):
        svc = _service(tmp_path)
        svc.store.set_project_value(
            "acme-founder-a1b2c3d4", "settings", {**self.RELAXED, "founder_first_person": True}
        )
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "acme-founder-a1b2c3d4")
        assert "Do NOT use founder / personal voice" not in prompt
        assert "Do NOT drift to a wrong brand" not in prompt
        # Universal bans stay
        assert "invent percentages" in prompt
        assert "risk-free" in prompt
        # Positive founder-voice guidance
        assert "first-person voice (I/my/we)" in prompt

    def test_relaxed_settings_do_not_force_first_person(self, tmp_path):
        svc = _service(tmp_path)
        svc.store.set_project_value("acme-labs-b2c3d4e5", "settings", self.RELAXED)
        record = {"title": "Mat", "text_content": "Body", "metadata_json": {}}
        prompt = svc._build_idea_generation_prompt(record, "acme-labs-b2c3d4e5")
        assert "Do NOT use founder / personal voice" not in prompt
        assert "Do NOT drift to a wrong brand" not in prompt
        assert "first-person voice (I/my/we)" not in prompt
        assert "invent percentages" in prompt
        assert "risk-free" in prompt

    def test_brand_voice_prefers_kv_over_file(self, tmp_path):
        svc = _service(tmp_path)
        voice_dir = tmp_path / "projects" / "proj-1"
        voice_dir.mkdir(parents=True)
        (voice_dir / "brand_voice.md").write_text("# File voice\n", encoding="utf-8")
        svc.store.set_project_value("proj-1", "brand_voice", "# KV voice\n")
        assert "# KV voice" in svc._load_brand_voice("proj-1")


class TestIdeaQualityGate:
    def test_rejects_invented_pct_when_absent_from_source(self):
        reason = IdeaLabService._idea_fails_quality_gate(
            "The 47% Difference", "You found a 4% gap", source_text="No numbers here"
        )
        assert reason and reason.startswith("invented_metrics:")

    def test_allows_pct_grounded_in_source(self):
        reason = IdeaLabService._idea_fails_quality_gate(
            "Reviews ate the morning",
            "The report showed a 4% drop before the fix",
            source_text="The report showed a 4% drop before the fix shipped.",
        )
        assert reason is None

    def test_rejects_ban_phrase_and_founder_voice(self):
        assert IdeaLabService._idea_fails_quality_gate(
            "Risk-free launch", "Easy money on the table", source_text=""
        )
        assert IdeaLabService._idea_fails_quality_gate(
            "Discovery", "I found the trap", source_text=""
        )

    def test_founder_voice_gate_respects_flag(self):
        # Default policy: founder I/my openers are dropped.
        assert IdeaLabService._idea_fails_quality_gate(
            "Discovery", "I found the trap", source_text=""
        )
        assert IdeaLabService._idea_fails_quality_gate(
            "Discovery", "I found that reviews ate the morning", source_text=""
        )
        # Founder-voice projects: the same openers pass.
        assert (
            IdeaLabService._idea_fails_quality_gate(
                "Discovery",
                "I found the trap",
                source_text="",
                ban_founder_voice=False,
            )
            is None
        )

    def test_invented_pct_rejected_even_without_founder_ban(self):
        reason = IdeaLabService._idea_fails_quality_gate(
            "The 47% Difference",
            "I found a 4% gap",
            source_text="No numbers here",
            ban_founder_voice=False,
        )
        assert reason and reason.startswith("invented_metrics:")

    def test_fresh_mining_gate_uses_project_policy(self, tmp_path):
        svc = _service(tmp_path)
        svc.store.set_project_value(
            "acme-founder-a1b2c3d4", "settings", {"ban_founder_voice": False}
        )
        _enriched_material(svc, "acme-founder-a1b2c3d4", text="Source has no numbers.")
        llm_payload = json.dumps(
            [
                {"title": "My own lesson", "hook_angle": "I found the trap"},
                {"title": "Clean angle", "hook_angle": "Company voice"},
            ]
        )
        svc._call_llm_for_enrichment = MagicMock(return_value=llm_payload)
        svc.enrich_all_pending = MagicMock()

        created = svc.generate_fresh_ideas_for_project("acme-founder-a1b2c3d4", max_ideas=5)

        # Founder first-person idea is kept because the project allows it.
        assert [c["title"] for c in created] == ["My own lesson", "Clean angle"]


class TestNoTagBleedOnMinedIdeas:
    def test_fresh_mining_does_not_copy_source_tags(self, tmp_path):
        svc = _service(tmp_path)
        material = svc.add_source_material(
            project_id="proj-1",
            text_content="Changelogs decide whether users notice a release.",
            title="Changelog note",
            tags=["launch-pack", "week-03", "2026-01-15"],
            metadata={"enrichment_status": "enriched", "key_points": ["changelog"]},
        )
        llm_payload = json.dumps(
            [
                {
                    "title": "Changelog before the launch",
                    "hook_angle": "A release nobody hears about did not ship.",
                    "target_platforms": ["twitter", "linkedin"],
                }
            ]
        )
        svc._call_llm_for_enrichment = MagicMock(return_value=llm_payload)
        svc.enrich_all_pending = MagicMock()

        created = svc.generate_fresh_ideas_for_project("proj-1", max_ideas=5)

        assert len(created) == 1
        tags = created[0]["tags"]
        assert "launch-pack" not in tags
        assert "week-03" not in tags
        assert "mined" in tags
        assert "fresh" in tags
        assert "twitter" in tags
        assert material["material_id"] in created[0]["source_material_ids"]

    def test_fresh_mining_skips_gated_bad_ideas(self, tmp_path):
        svc = _service(tmp_path)
        _enriched_material(svc, "proj-1", text="No percentages in this source.")
        llm_payload = json.dumps(
            [
                {"title": "The 47% Difference", "hook_angle": "You found a 4% gap"},
                {"title": "Changelog before launch", "hook_angle": "Write the note users will read"},
            ]
        )
        svc._call_llm_for_enrichment = MagicMock(return_value=llm_payload)
        svc.enrich_all_pending = MagicMock()

        created = svc.generate_fresh_ideas_for_project("proj-1", max_ideas=5)

        assert [c["title"] for c in created] == ["Changelog before launch"]
