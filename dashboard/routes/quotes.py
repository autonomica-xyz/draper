"""Quote-post and human-handoff JSON routes.

* ``GET  /api/quotes`` -- list quote drafts
* ``POST /api/quotes`` -- create a gated quote draft
* ``POST /api/quotes/{review_id}/schedule`` -- schedule a quote (blocked for draft-only)
* ``GET  /api/handoff`` -- list ready handoff cards
* ``POST /api/handoff/{handoff_id}`` -- mark handed_off / posted / expired
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from dashboard.dependencies import get_container
from dashboard.middleware.auth import (
    _default_project_id_for_request,
    _request_principal,
    _require_project_access,
)
from services.quote_service import QuoteService
from services.reply_handoff import ReplyHandoffService

router = APIRouter()


def _quote_service(container: Any) -> QuoteService:
    return QuoteService(
        feedback_manager=container.feedback_manager,
        project_manager=container.project_manager,
        store=container.store,
    )


def _handoff_service(container: Any) -> ReplyHandoffService:
    return ReplyHandoffService(
        store=container.store,
        project_manager=container.project_manager,
        feedback_manager=container.feedback_manager,
        publishing_service=getattr(container, "publishing_service", None),
    )


@router.get("/api/quotes")
async def api_list_quotes(
    request: Request,
    status: Optional[str] = None,
    limit: int = 20,
    project_id: Optional[str] = None,
    container: Any = Depends(get_container),
):
    principal = _request_principal(request)
    if not project_id:
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if project_id:
        _require_project_access(request, project_id, "viewer")
    elif principal.is_scoped:
        return {"success": False, "error": "project_id is required"}
    result = await run_in_threadpool(
        _quote_service(container).list_quotes,
        project_id,
        status=status,
        limit=limit,
    )
    return {"success": True, **result}


@router.post("/api/quotes")
async def api_create_quote(
    request: Request,
    container: Any = Depends(get_container),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Invalid JSON body"}

    project_id = body.get("project_id") or await run_in_threadpool(
        _default_project_id_for_request, request
    )
    if not project_id:
        return {"success": False, "error": "project_id is required"}
    _require_project_access(request, project_id, "editor")
    result = await run_in_threadpool(
        _quote_service(container).create_quote,
        project_id,
        body.get("content") or "",
        body.get("quote_post_url") or "",
        quote_angle=body.get("quote_angle") or "",
        platform=body.get("platform") or "twitter",
        channel="API",
        rotate_if_blocked=bool(body.get("rotate_if_blocked")),
    )
    return result


@router.post("/api/quotes/{review_id}/schedule")
async def api_schedule_quote(
    review_id: str,
    request: Request,
    container: Any = Depends(get_container),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    def _checked_schedule():
        from data.review_models import ReviewAction
        from services.review_workflow_service import ReviewTransitionError

        record = container.feedback_manager._load_review_record(review_id)
        if not record:
            return {"success": False, "error": f"Quote not found: {review_id}"}
        project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
        if not project_id:
            return {"success": False, "error": "Quote has no project_id"}
        _require_project_access(request, project_id, "publisher")
        try:
            if record.get("status") == "pending_review":
                container.review_workflow.transition(
                    review_id, ReviewAction.APPROVE, feedback=body.get("feedback") or ""
                )
            scheduled = container.review_workflow.transition(
                review_id,
                ReviewAction.SCHEDULE,
                feedback=body.get("feedback") or "Quote approved and scheduled",
                scheduled_date=body.get("scheduled_date"),
                use_next_slot=bool(body.get("use_next_slot")),
            )
        except ReviewTransitionError as exc:
            return {"success": False, "error": exc.message, "code": exc.code}
        raw = scheduled.raw
        return {
            "success": True,
            "review_id": review_id,
            "status": raw.get("status"),
            "scheduled_at": raw.get("scheduled_at"),
            "draft_id": raw.get("draft_id"),
        }

    try:
        return await run_in_threadpool(_checked_schedule)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@router.get("/api/handoff")
async def api_list_handoff(
    request: Request,
    status: Optional[str] = "ready",
    project_id: Optional[str] = None,
    container: Any = Depends(get_container),
):
    principal = _request_principal(request)
    if not project_id:
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if project_id:
        _require_project_access(request, project_id, "viewer")
    elif principal.is_scoped:
        return {"success": False, "error": "project_id is required"}
    result = await run_in_threadpool(
        _handoff_service(container).list_queue,
        project_id,
        status=status,
    )
    return {"success": True, **result}


@router.post("/api/handoff/{handoff_id}")
async def api_mark_handoff(
    handoff_id: str,
    request: Request,
    container: Any = Depends(get_container),
):
    try:
        body = await request.json()
    except Exception:
        body = {}
    service = _handoff_service(container)
    record = await run_in_threadpool(service.get, handoff_id)
    if not record:
        return {"success": False, "error": f"Handoff not found: {handoff_id}"}
    project_id = record.get("project_id")
    if not project_id:
        return {"success": False, "error": "Handoff record is missing project_id"}
    _require_project_access(request, project_id, "publisher")
    result = await run_in_threadpool(
        service.mark, handoff_id, body.get("status") or "handed_off"
    )
    from services.audit_log import record_audit_event

    record_audit_event(
        container.store,
        action="mark_handoff",
        project_id=project_id,
        review_id=record.get("review_id"),
        metadata={"handoff_id": handoff_id, "status": body.get("status") or "handed_off"},
    )
    return result
