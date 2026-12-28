#!/usr/bin/env python3
"""Print/assert Idea Lab generation prompts under different voice settings.

Fixture-only: builds a temp SQLiteStore with fictional projects and renders ``_build_idea_generation_prompt`` locally. No LLM
calls, no paid API usage.

Usage::

    python scripts/print_idea_lab_prompts.py            # print + assert
    python scripts/print_idea_lab_prompts.py --quiet    # assert only
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data.sqlite_store import SQLiteStore  # noqa: E402
from services.idea_lab import IdeaLabService  # noqa: E402

FOUNDER_BAN = "Do NOT use founder / personal voice"
DRIFT_BAN = "Do NOT drift to a wrong brand"
FOUNDER_GUIDANCE = "first-person voice (I/my/we)"
INVENT_BAN = "invent percentages"
RISK_BAN = "risk-free"

RELAXED = {"ban_founder_voice": False, "ban_brand_drift": False}

# project_id -> (settings, prompt must contain, prompt must NOT contain)
EXPECTATIONS = {
    "strict-default": ({}, [FOUNDER_BAN, DRIFT_BAN, INVENT_BAN, RISK_BAN], [FOUNDER_GUIDANCE]),
    "founder-voice": (
        {**RELAXED, "founder_first_person": True},
        [INVENT_BAN, RISK_BAN, FOUNDER_GUIDANCE],
        [FOUNDER_BAN, DRIFT_BAN],
    ),
    "company-relaxed": (
        RELAXED,
        [INVENT_BAN, RISK_BAN],
        [FOUNDER_BAN, DRIFT_BAN, FOUNDER_GUIDANCE],
    ),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true", help="assert only, no print")
    args = parser.parse_args()

    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteStore(data_dir=tmp)
        svc = IdeaLabService(store)
        record = {
            "title": "Fixture material",
            "text_content": "Fixture body text with a 4% grounded figure.",
            "metadata_json": {"enrichment_status": "enriched"},
        }
        for project_id, (settings, must_have, must_not_have) in EXPECTATIONS.items():
            store.set_project_value(project_id, "settings", settings)
            prompt = svc._build_idea_generation_prompt(record, project_id)
            policy = svc._resolve_voice_ban_policy(project_id)
            for needle in must_have:
                if needle not in prompt:
                    print(f"FAIL {project_id}: missing {needle!r}")
                    failures += 1
            for needle in must_not_have:
                if needle in prompt:
                    print(f"FAIL {project_id}: must not contain {needle!r}")
                    failures += 1
            if not args.quiet:
                print(f"===== {project_id} policy={policy} =====")
                print(prompt)
                print()

    if failures:
        print(f"{failures} assertion failure(s)")
        return 1
    print("All project prompt assertions passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
