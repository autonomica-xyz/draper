"""First-class quote-post workflow (content_type=quote).

A quote is a review record whose ``post_data`` carries:

* ``content_type = "quote"``
* ``quote_post_url`` -- the X post being quoted (Typefully v2)
* ``quote_angle`` -- rotation tag (comparison, data, wit, contrarian, ...)
* ``lint_mode = "quote"`` so Truth-Lint runs in quote mode
"""

from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlparse

from services.publish_safety import evaluate_publish_safety
from services.quote_angles import QUOTE_CONTENT_TYPE, QuoteAngleService
from services.url_verifier import hostname_is_ssrf_safe

QUOTE_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "mobile.x.com",
    }
)


def is_quote(record: Dict[str, Any]) -> bool:
    post = record.get("post_data") or {}
    kind = str(post.get("content_type") or post.get("kind") or "").strip().lower()
    if kind in {QUOTE_CONTENT_TYPE, "quote_tweet", "quote-post"}:
        return True
    return bool(post.get("quote_post_url"))


def quote_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    post = record.get("post_data") or {}
    return {
        "review_id": record.get("review_id"),
        "status": record.get("status"),
        "platform": post.get("platform", ""),
        "content": post.get("content", ""),
        "content_type": post.get("content_type", QUOTE_CONTENT_TYPE),
        "quote_post_url": post.get("quote_post_url", ""),
        "quote_angle": post.get("quote_angle", ""),
        "scheduled_at": record.get("scheduled_at"),
        "draft_id": record.get("draft_id"),
        "draft_url": record.get("draft_url"),
        "created_at": record.get("created_at"),
    }


def validate_quote_post_url(url: str, *, verify_dns: bool = False) -> Optional[str]:
    """Return an error string when ``url`` is not a safe X/Twitter status URL."""
    raw = (url or "").strip()
    if not raw:
        return "quote_post_url is required"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        return "quote_post_url must be an http(s) URL"
    host = (parsed.hostname or "").strip().lower()
    if host not in QUOTE_HOSTS:
        return "quote_post_url must point at an x.com or twitter.com status"
    if "/status/" not in (parsed.path or ""):
        return "quote_post_url must include a /status/ path"
    if verify_dns:
        ok, reason = hostname_is_ssrf_safe(host)
        if not ok:
            return f"quote_post_url failed SSRF checks ({reason})"
    return None


class QuoteService:
    def __init__(
        self,
        feedback_manager,
        project_manager=None,
        store=None,
        angle_service: Optional[QuoteAngleService] = None,
    ):
        self.feedback_manager = feedback_manager
        self.project_manager = project_manager
        self.store = (
            store
            or getattr(feedback_manager, "store", None)
            or getattr(project_manager, "store", None)
        )
        self.angles = angle_service or QuoteAngleService(
            store=self.store, project_manager=project_manager
        )

    def create_quote(
        self,
        project_id: str,
        content: str,
        quote_post_url: str,
        *,
        quote_angle: str = "",
        platform: str = "twitter",
        channel: str = "MCP",
        rotate_if_blocked: bool = False,
    ) -> Dict[str, Any]:
        if not project_id:
            return {"success": False, "error": "project_id is required"}
        url_error = validate_quote_post_url(quote_post_url)
        if url_error:
            return {"success": False, "error": url_error}
        if not (content or "").strip():
            return {"success": False, "error": "content is required"}

        config = self.angles.config(project_id)
        requested = (quote_angle or "").strip().lower()
        if requested and requested not in config["angles"]:
            # Project-configured extra angles are allowed; unknown tags still
            # participate in cooldown tracking so operators can introduce them.
            pass
        pick = self.angles.next_available_angle(project_id, preferred=requested)
        if requested:
            cooldown = self.angles.angle_on_cooldown(project_id, requested)
            if cooldown is not None:
                if not rotate_if_blocked:
                    return {
                        "success": False,
                        "error": (
                            f"Quote angle {requested!r} is on cooldown until "
                            f"{cooldown['ready_at']}"
                        ),
                        "code": "quote_angle_cooldown",
                        "cooldown": cooldown,
                        "next_angle": pick.get("angle") or "",
                    }
                requested = pick.get("angle") or ""
                if not requested:
                    return {
                        "success": False,
                        "error": "All quote angles are on cooldown",
                        "code": "quote_angle_cooldown",
                        "blocked": pick.get("blocked") or [],
                    }
        elif pick.get("available"):
            requested = pick.get("angle") or ""
        else:
            return {
                "success": False,
                "error": "All quote angles are on cooldown",
                "code": "quote_angle_cooldown",
                "blocked": pick.get("blocked") or [],
            }

        post_data = {
            "project_id": project_id,
            "platform": platform or "twitter",
            "content_type": QUOTE_CONTENT_TYPE,
            "content": content,
            "quote_post_url": quote_post_url.strip(),
            "quote_angle": requested,
            "lint_mode": "quote",
            "kind": "quote",
        }
        probe = {"project_id": project_id, "post_data": post_data}
        safety = evaluate_publish_safety(
            probe, store=self.store, platform=platform or "twitter", verify_urls=False
        )
        if not safety.get("ok"):
            return {
                "success": False,
                "error": safety.get("reason"),
                "code": safety.get("code"),
                "gate": safety.get("gate"),
                "truth_lint": safety.get("truth_lint"),
            }

        record = self.feedback_manager.add_for_review(post_data, channel=channel)
        self.angles.record_use(
            project_id, requested, review_id=str(record.get("review_id") or "")
        )
        return {
            "success": True,
            "review_id": record.get("review_id"),
            "status": record.get("status"),
            "quote": quote_summary(record),
            "gate": record.get("pre_publish_gate"),
            "truth_lint": record.get("truth_lint"),
        }

    def list_quotes(
        self,
        project_id: str,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        if self.store is None:
            return {"count": 0, "items": []}
        records = self.store.list_review_records(project_id=project_id) or []
        quotes = [r for r in records if is_quote(r)]
        if status:
            quotes = [r for r in quotes if r.get("status") == status]
        quotes.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        quotes = quotes[: max(1, min(int(limit or 20), 200))]
        return {"count": len(quotes), "items": [quote_summary(r) for r in quotes]}


__all__ = [
    "QUOTE_CONTENT_TYPE",
    "QuoteService",
    "is_quote",
    "quote_summary",
    "validate_quote_post_url",
]
