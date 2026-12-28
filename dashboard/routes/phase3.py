"""Phase 3 dashboard routes: funnel attribution, co-write, GSC, audit, weekly pack."""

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

router = APIRouter()


def _project_id(request: Request, body: Optional[dict] = None) -> Optional[str]:
    body = body or {}
    return (
        request.query_params.get("project_id")
        or body.get("project_id")
        or _default_project_id_for_request(request)
    )


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _require_project(request: Request, project_id: Optional[str], role: str) -> str:
    if not project_id:
        raise ValueError("project_id is required")
    _require_project_access(request, project_id, role)
    return project_id


@router.post("/api/analytics/plausible/import")
async def api_import_plausible(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "publisher")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.funnel_attribution import FunnelAttributionStore

    def _run():
        return FunnelAttributionStore(container.store).import_plausible(
            project_id, body.get("payload", body.get("metrics", body))
        )

    try:
        return await run_in_threadpool(_run)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/analytics/plausible/sync")
async def api_sync_plausible(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "publisher")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.funnel_attribution import FunnelAttributionStore, PlausibleClient

    def _run():
        # Credentials and host come from server env / per-project config only.
        client = PlausibleClient(
            project_manager=container.project_manager,
            project_id=project_id,
        )
        return FunnelAttributionStore(container.store).sync_plausible(
            project_id, client=client, period=str(body.get("period") or "7d")
        )

    try:
        return await run_in_threadpool(_run)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/analytics/gsc/import")
async def api_import_gsc_metrics(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "publisher")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.funnel_attribution import FunnelAttributionStore

    try:
        return await run_in_threadpool(
            FunnelAttributionStore(container.store).import_gsc_metrics,
            project_id,
            body.get("payload", body.get("metrics", body)),
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/analytics/funnel/import")
async def api_import_funnel(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "publisher")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.funnel_attribution import FunnelAttributionStore

    try:
        return await run_in_threadpool(
            FunnelAttributionStore(container.store).import_conversions,
            project_id,
            body.get("payload", body.get("events", body)),
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/analytics/linkedin/import")
async def api_import_linkedin(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "publisher")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.linkedin_metrics import import_linkedin_metrics
    from services.reply_metrics import social_set_ids_for_project

    try:
        social_set_ids = [
            str(item) for item in social_set_ids_for_project(container.project_manager, project_id)
        ]
        return await run_in_threadpool(
            lambda: import_linkedin_metrics(
                container.store,
                project_id,
                metrics=body.get("metrics"),
                csv_text=body.get("csv_text"),
                data_dir=str(container.store.data_dir),
                social_set_ids=social_set_ids,
            )
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.get("/api/analytics/funnel")
async def api_funnel_summary(request: Request, container: Any = Depends(get_container)):
    try:
        project_id = _require_project(request, _project_id(request), "viewer")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.funnel_attribution import FunnelAttributionStore

    summary = await run_in_threadpool(
        FunnelAttributionStore(container.store).funnel_summary, project_id
    )
    return {"success": True, **summary}


@router.get("/api/analytics/funnel/rankings")
async def api_funnel_rankings(request: Request, container: Any = Depends(get_container)):
    try:
        project_id = _require_project(request, _project_id(request), "viewer")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from analytics.analytics_optimizer import AnalyticsOptimizer

    def _run():
        optimizer = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(container.store.data_dir),
            store=container.store,
            project_id=project_id,
        )
        recs = optimizer.generate_content_recommendations()
        return {
            "success": True,
            "project_id": project_id,
            "ranking_basis": recs.get("ranking_basis"),
            "pillars_to_increase": recs.get("pillars_to_increase") or [],
            "pillars_to_decrease": recs.get("pillars_to_decrease") or [],
            "hooks_to_use": recs.get("hooks_to_use") or [],
            "funnel": recs.get("funnel") or {},
        }

    return await run_in_threadpool(_run)


@router.post("/api/ideas/gsc-opportunities")
async def api_import_gsc_opportunities(
    request: Request, container: Any = Depends(get_container)
):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "editor")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    from services.gsc_opportunities import GscOpportunityImporter

    try:
        return await run_in_threadpool(
            GscOpportunityImporter(container.store).import_opportunities,
            project_id,
            body.get("payload", body.get("rows", body)),
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/generate/long-form")
async def api_generate_long_form(request: Request, container: Any = Depends(get_container)):
    body = await _json_body(request)
    try:
        project_id = _require_project(request, _project_id(request, body), "editor")
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    mode = str(body.get("mode") or body.get("template") or "").strip().lower()
    if mode != "co_write":
        return {"success": False, "error": "Use mode=co_write for owned-channel co-writing"}
    from services.co_write import CoWriteService

    def _run():
        result = CoWriteService(
            container.store, project_manager=container.project_manager
        ).generate(
            project_id,
            topic=str(body.get("topic") or ""),
            format=str(body.get("format") or "newsletter"),
            human_intro=str(body.get("human_intro") or ""),
            human_take=str(body.get("human_take") or ""),
            include_promo=bool(body.get("include_promo", True)),
        )
        post = {
            "project_id": project_id,
            "platform": "long_form",
            "content_type": result.get("format") or "newsletter",
            "content": result.get("html") or "",
            "rationale": result.get("rationale") or "",
            "source_citations": result.get("source_citations") or [],
            "co_write": result,
        }
        record = container.feedback_manager.add_for_review(post, "API")
        result["review_id"] = record.get("review_id")
        return result

    return await run_in_threadpool(_run)


@router.get("/api/audit-log")
async def api_audit_log(request: Request, container: Any = Depends(get_container)):
    principal = _request_principal(request)
    project_id = request.query_params.get("project_id") or _default_project_id_for_request(
        request
    )
    from services.audit_log import list_audit_events

    if project_id:
        _require_project_access(request, project_id, "viewer")
        events = await run_in_threadpool(
            lambda: list_audit_events(
                container.store,
                project_id=project_id,
                review_id=request.query_params.get("review_id"),
                action=request.query_params.get("action"),
                limit=int(request.query_params.get("limit") or 100),
            )
        )
        return {"success": True, "project_id": project_id, "events": events}
    if principal.is_scoped:
        events = []
        for pid in principal.project_ids:
            events.extend(
                list_audit_events(container.store, project_id=pid, limit=100)
            )
        return {"success": True, "events": events}
    events = await run_in_threadpool(
        lambda: list_audit_events(container.store, limit=100)
    )
    return {"success": True, "events": events}


@router.get("/api/weekly-approval-pack")
async def api_weekly_approval_pack(
    request: Request, container: Any = Depends(get_container)
):
    principal = _request_principal(request)
    project_id = request.query_params.get("project_id")
    from services.weekly_approval_pack import WeeklyApprovalPackService

    if project_id:
        _require_project_access(request, project_id, "viewer")
        project_ids = [project_id]
    elif principal.is_admin:
        project_ids = None
    else:
        project_ids = list(principal.project_ids)
        if not project_ids:
            return {"success": False, "error": "project_id is required"}
    pack = await run_in_threadpool(
        WeeklyApprovalPackService(
            project_manager=container.project_manager,
            store=container.store,
            feedback_manager=container.feedback_manager,
        ).build_pack,
        project_ids,
    )
    return {"success": True, **pack}
