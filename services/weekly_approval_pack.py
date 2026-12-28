"""Cross-project weekly approval pack for fleet review."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from analytics.funnel_attribution import FunnelAttributionStore
from services.approval_digest import ApprovalDigestService
from services.gate_metrics import gate_pass_rate
from services.reply_handoff import HANDOFF_READY, ReplyHandoffService, handoff_card


def _review_citations(record: Dict[str, Any]) -> List[Any]:
    citations = record.get("source_citations")
    if citations:
        return list(citations)
    post = record.get("post_data") or {}
    return list(post.get("source_citations") or [])


def _review_rationale(record: Dict[str, Any]) -> str:
    return str(
        record.get("rationale")
        or (record.get("post_data") or {}).get("rationale")
        or ""
    )


class WeeklyApprovalPackService:
    def __init__(
        self,
        project_manager: Any = None,
        store: Any = None,
        feedback_manager: Any = None,
    ):
        self.project_manager = project_manager
        self.store = store or getattr(feedback_manager, "store", None)
        self.feedback_manager = feedback_manager
        self.digest = ApprovalDigestService(
            project_manager=project_manager,
            store=self.store,
            feedback_manager=feedback_manager,
        )
        self.handoff = ReplyHandoffService(
            store=self.store,
            project_manager=project_manager,
            feedback_manager=feedback_manager,
        )
        self.funnel = FunnelAttributionStore(self.store) if self.store is not None else None

    def build_pack(
        self,
        project_ids: Optional[List[str]] = None,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        week_ago = now - timedelta(days=7)
        digest = self.digest.build_digest(project_ids=project_ids)
        projects = []
        for bucket in digest.get("projects") or []:
            project_id = bucket.get("project_id")
            pending = []
            for record in self.store.list_review_records(project_id=project_id) or []:
                if record.get("status") not in {"pending_review", "needs_work"}:
                    continue
                review_id = record.get("review_id")
                pending.append(
                    {
                        "review_id": review_id,
                        "status": record.get("status"),
                        "platform": (record.get("post_data") or {}).get("platform"),
                        "rationale": _review_rationale(record),
                        "source_citations": _review_citations(record),
                        "content_preview": str(
                            (record.get("post_data") or {}).get("content") or ""
                        )[:160],
                        "links": {
                            "approve": f"/api/content/{review_id}/approve",
                            "decline": f"/api/decline/{review_id}",
                            "handoff": f"/api/handoff/{review_id}",
                        },
                    }
                )
            gate = gate_pass_rate(self.store, project_id) if self.store is not None else {}
            top_angle = self._top_funnel_angle(project_id, week_ago)
            handoff_cards = []
            for card in bucket.get("handoff") or []:
                handoff_cards.append(card if "why" in card else handoff_card(card))
            if not handoff_cards:
                listed = self.handoff.list_queue(project_id, status=HANDOFF_READY, expire=False)
                handoff_cards = listed.get("items") or []
            projects.append(
                {
                    "project_id": project_id,
                    "name": bucket.get("name") or project_id,
                    "pending": pending,
                    "gate": {
                        "pass_rate": gate.get("pass_rate"),
                        "passed": gate.get("passed"),
                        "total": gate.get("total"),
                        "top_rejection_tags": gate.get("top_rejection_tags")
                        or gate.get("top_tags")
                        or [],
                    },
                    "top_funnel_angle": top_angle,
                    "handoff": handoff_cards,
                    "counts": {
                        "pending": len(pending),
                        "handoff": len(handoff_cards),
                    },
                }
            )
        return {
            "generated_at": now.isoformat(),
            "week_of": week_ago.date().isoformat(),
            "projects": projects,
            "totals": {
                "projects": len(projects),
                "pending": sum(p["counts"]["pending"] for p in projects),
                "handoff": sum(p["counts"]["handoff"] for p in projects),
            },
        }

    def _top_funnel_angle(self, project_id: str, since: datetime) -> Dict[str, Any]:
        if self.funnel is None:
            return {}
        summary = self.funnel.funnel_summary(project_id)
        by_pillar = (summary.get("conversions") or {}).get("by_pillar") or {}
        if by_pillar:
            pillar, stats = max(
                by_pillar.items(),
                key=lambda item: (
                    float(item[1].get("revenue") or 0),
                    float(item[1].get("events") or 0),
                ),
            )
            return {
                "pillar": pillar,
                "revenue": stats.get("revenue"),
                "events": stats.get("events"),
                "source": "funnel",
            }
        human_floor = summary.get("human_floor") or {}
        if human_floor.get("qualified_visits"):
            return {
                "pillar": "",
                "qualified_visits": human_floor.get("qualified_visits"),
                "source": "plausible_human_floor",
            }
        return {"source": "social_fallback", "pillar": ""}
