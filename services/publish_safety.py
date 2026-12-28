"""Compose PrePublishGate + Truth-Lint into one safety evaluation."""

from __future__ import annotations

from typing import Any, Dict, Optional

from services.pre_publish_gate import PrePublishGate
from services.truth_lint import TruthLintEngine
from services.url_verifier import UrlVerifier

GATE_BLOCKED = "GATE_BLOCKED"
TRUTH_LINT_BLOCKED = "TRUTH_LINT_BLOCKED"


def evaluate_publish_safety(
    record: Dict[str, Any],
    *,
    store: Any = None,
    platform: str = "",
    url_verifier: Optional[UrlVerifier] = None,
    verify_urls: Optional[bool] = None,
    recent_published=None,
) -> Dict[str, Any]:
    gate = PrePublishGate(store=store).evaluate_record(
        record,
        platform=platform,
        recent_published=recent_published,
    )
    lint = TruthLintEngine(store=store, url_verifier=url_verifier).evaluate_record(
        record,
        verify_urls=verify_urls,
    )
    ok = gate.ok and lint.ok
    reasons = []
    if not gate.ok:
        reasons.append(gate.summary())
    if not lint.ok:
        reasons.append(lint.summary())
    code = None
    if not gate.ok:
        code = GATE_BLOCKED
    elif not lint.ok:
        code = TRUTH_LINT_BLOCKED
    return {
        "ok": ok,
        "code": code,
        "reason": "; ".join(reasons) if reasons else "publish safety passed",
        "gate": gate.to_dict(),
        "truth_lint": lint.to_dict(),
    }


def attach_safety_findings(record: Dict[str, Any], safety: Dict[str, Any]) -> Dict[str, Any]:
    record["pre_publish_gate"] = safety.get("gate")
    record["truth_lint"] = safety.get("truth_lint")
    record["publish_safety_ok"] = bool(safety.get("ok"))
    return record
