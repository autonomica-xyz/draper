"""Reply workflow + approval-digest JSON routes.

Replies are review records (``content_type=reply`` with reply_to_url /
reply_to_post_id / reply_target_author in ``post_data``), so the existing
review routes keep working for them. These routes add the reply-specific
surface:

* ``GET  /api/replies`` -- list reply drafts (status filter)
* ``POST /api/replies`` -- create a guarded reply draft
* ``POST /api/replies/{review_id}/schedule`` -- guarded scheduling
* ``POST /api/replies/sync-metrics`` -- queue the metrics sync job
* ``GET  /api/approval-digest`` -- pending replies + posts per project
  (optionally ``?post=1`` to send to ``DRAPER_DIGEST_WEBHOOK_URL``)

All handlers are project-scoped (``_require_project_access``) and run
their sync service calls on the threadpool.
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
from services.approval_digest import ApprovalDigestService
from services.reply_service import ReplyService

router = APIRouter()


def _reply_service(container: Any) -> ReplyService:
    return ReplyService(
        feedback_manager=container.feedback_manager,
        review_workflow=container.review_workflow,
        project_manager=container.project_manager,
        store=container.store,
    )


def _digest_service(container: Any) -> ApprovalDigestService:
    return ApprovalDigestService(
        project_manager=container.project_manager,
        store=container.store,
        feedback_manager=container.feedback_manager,
    )


@router.get("/api/replies")
async def api_list_replies(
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
        _reply_service(container).list_replies,
        project_id,
        status=status,
        limit=limit,
    )
    return {"success": True, **result}


@router.post("/api/replies")
async def api_create_reply(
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

    content = body.get("content") or ""
    reply_to_url = body.get("reply_to_url") or ""
    if not reply_to_url:
        return {"success": False, "error": "reply_to_url is required"}
    if not content.strip():
        return {"success": False, "error": "content is required"}

    result = await run_in_threadpool(
        _reply_service(container).create_reply,
        project_id,
        content,
        reply_to_url,
        reply_to_post_id=body.get("reply_to_post_id") or "",
        reply_target_author=body.get("reply_target_author") or "",
        platform=body.get("platform") or "twitter",
        channel="API",
    )
    return result


@router.post("/api/replies/{review_id}/schedule")
async def api_schedule_reply(
    review_id: str,
    request: Request,
    container: Any = Depends(get_container),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    def _checked_schedule():
        service = _reply_service(container)
        record = container.feedback_manager._load_review_record(review_id)
        if not record:
            return {"success": False, "error": f"Reply not found: {review_id}"}
        project_id = record.get("project_id") or (record.get("post_data") or {}).get("project_id")
        if not project_id:
            return {"success": False, "error": "Reply has no project_id"}
        _require_project_access(request, project_id, "publisher")
        return service.schedule_reply(
            review_id,
            scheduled_date=body.get("scheduled_date"),
            feedback=body.get("feedback") or "",
        )

    try:
        return await run_in_threadpool(_checked_schedule)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/replies/sync-metrics")
async def api_sync_reply_metrics(
    request: Request,
    container: Any = Depends(get_container),
):
    project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if not project_id:
        return {"success": False, "error": "project_id is required"}
    _require_project_access(request, project_id, "publisher")

    def _enqueue():
        return container.job_queue.enqueue(
            "sync_reply_metrics",
            project_id=project_id,
            payload={"project_id": project_id},
        )

    job = await run_in_threadpool(_enqueue)
    return {"success": True, "queued": True, "job_id": job["job_id"]}


@router.get("/api/approval-digest")
async def api_approval_digest(
    request: Request,
    project_id: Optional[str] = None,
    post: bool = False,
    container: Any = Depends(get_container),
):
    principal = _request_principal(request)
    if project_id:
        _require_project_access(request, project_id, "viewer")
        project_ids = [project_id]
    else:
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
        if principal.is_scoped and not principal.is_admin:
            project_ids = list(principal.project_ids)
        elif project_id:
            project_ids = None  # admin without explicit project: all projects
        else:
            project_ids = None

    def _build():
        digest = _digest_service(container).build_digest(project_ids=project_ids)
        if post:
            digest["webhook"] = _digest_service(container).post_to_webhook(digest)
        return digest

    return await run_in_threadpool(_build)
