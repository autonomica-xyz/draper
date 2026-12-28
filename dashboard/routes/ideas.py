"""Idea Lab routes extracted from ``unified_dashboard.py:main()``.

Each route body is a verbatim copy of the corresponding inline closure with
the standard mechanical substitutions applied across the plan:

* ``@app.<method>`` decorators become ``@router.<method>``.
* ``dashboard_instance.<collaborator>`` becomes ``Depends(get_<collaborator>)``
  (or ``container.<collaborator>`` via ``Depends(get_container)`` for
  one-off accesses such as ``feedback_manager``).

Threat T-03-03-05: editor-role checks via
``_resource_project_id("material"|"idea", id)`` +
``_require_project_access`` are preserved verbatim so scoped tokens
cannot mutate another project's materials or ideas.

Event-loop safety: the LLM-backed operations (idea generation, mining,
approve-and-generate) enqueue ``generate_ideas`` / ``approve_and_generate``
jobs instead of running inline; every remaining sync service call
(SQLite via IdeaLabService, URL fetches) runs through
``run_in_threadpool`` so nothing blocks the loop.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from dashboard.dependencies import (
    get_container,
    get_idea_lab,
    get_job_queue,
)
from dashboard.middleware.auth import (
    _default_project_id_for_request,
    _require_project_access,
)

router = APIRouter()


@router.post("/api/ideas/materials")
async def api_create_source_material(
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Invalid JSON body"}

    def _create_material():
        project_id = body.get("project_id")
        if not project_id:
            project_id = _default_project_id_for_request(request)
        if not project_id:
            return {"success": False, "error": "project_id is required"}
        _require_project_access(request, project_id, "editor")

        material = idea_lab.add_source_material(
            project_id=project_id,
            url=body.get("url"),
            text_content=body.get("text_content"),
            note=body.get("note"),
            title=body.get("title"),
            tags=body.get("tags"),
        )

        try:
            material_id = (
                material.get("material_id")
                if isinstance(material, dict)
                else getattr(material, "material_id", None)
            )
            if material_id:
                material = idea_lab.enrich_source_material(material_id)
        except Exception:
            pass

        return {"success": True, "material": material}

    try:
        return await run_in_threadpool(_create_material)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        print(f"Create source material failed: {e}")
        return {"success": False, "error": "Failed to create source material"}


@router.get("/api/ideas/materials")
async def api_list_source_materials(
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    def _list_materials():
        try:
            project_id = request.query_params.get("project_id")
            if not project_id:
                project_id = _default_project_id_for_request(request)
            if not project_id:
                return {"success": False, "error": "project_id is required"}
            _require_project_access(request, project_id, "viewer")

            material_type = request.query_params.get("type")
            limit_str = request.query_params.get("limit")
            limit = int(limit_str) if limit_str else None

            items = idea_lab.list_source_material(
                project_id=project_id,
                material_type=material_type,
                limit=limit,
            )
            return {
                "success": True,
                "total": len(items),
                "items": [item.to_dict() for item in items],
            }
        except Exception as e:
            print(f"List source materials failed: {e}")
            return {"success": False, "error": "Failed to list source materials"}

    return await run_in_threadpool(_list_materials)


@router.get("/api/ideas/materials/{material_id}")
async def api_get_source_material(
    material_id: str,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        material = await run_in_threadpool(idea_lab.get_source_material, material_id)
        if material is None:
            return {"success": False, "error": "Not found"}
        return {"success": True, "material": material.to_dict()}
    except Exception as e:
        print(f"Get source material failed for {material_id}: {e}")
        return {"success": False, "error": "Failed to load source material"}


@router.put("/api/ideas/materials/{material_id}")
async def api_update_source_material(
    material_id: str,
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Invalid JSON body"}

    def _update_material():
        allowed_fields = (
            "title",
            "note",
            "tags",
            "source_attribution",
            "text_content",
            "url",
        )
        updates = {k: v for k, v in body.items() if k in allowed_fields}
        material = idea_lab.update_source_material(
            material_id, **updates
        )
        return {"success": True, "material": material}

    try:
        return await run_in_threadpool(_update_material)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        print(f"Update source material failed for {material_id}: {e}")
        return {"success": False, "error": "Failed to update source material"}


@router.delete("/api/ideas/materials/{material_id}")
async def api_delete_source_material(
    material_id: str,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        deleted = await run_in_threadpool(idea_lab.delete_source_material, material_id)
        if not deleted:
            return {"success": False, "error": "Not found"}
        return {"success": True, "deleted": True}
    except Exception as e:
        print(f"Delete source material failed for {material_id}: {e}")
        return {"success": False, "error": "Failed to delete source material"}


@router.post("/api/ideas/materials/{material_id}/enrich")
async def api_enrich_source_material(
    material_id: str,
    idea_lab: Any = Depends(get_idea_lab),
):
    def _enrich():
        return idea_lab.enrich_source_material(material_id)

    try:
        enriched = await run_in_threadpool(_enrich)
        return {"success": True, "material": enriched}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        print(f"Source material enrichment failed for {material_id}: {e}")
        return {"success": False, "error": "Enrichment failed"}


@router.post("/api/ideas/materials/enrich-batch")
async def api_enrich_batch(
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    project_id = body.get("project_id")
    if not project_id:
        # SQLite current-project read -- run off the event loop.
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if not project_id:
        return {"success": False, "error": "project_id is required"}
    _require_project_access(request, project_id, "editor")

    counts = await run_in_threadpool(idea_lab.enrich_all_pending, project_id)
    return {"success": True, "counts": counts}


@router.post("/api/ideas/materials/{material_id}/generate-ideas")
async def api_generate_ideas_for_material(
    material_id: str,
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
    job_queue: Any = Depends(get_job_queue),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    project_id = body.get("project_id")
    if not project_id:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "project_id is required in request body"},
        )
    _require_project_access(request, project_id, "editor")

    # Cheap pre-flight (SQLite only) so callers keep the old 400 semantics
    # for missing / un-enriched materials; the LLM work itself is queued.
    material = await run_in_threadpool(idea_lab.get_source_material, material_id)
    if material is None:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": f"Source material '{material_id}' not found",
            },
        )
    enrichment_status = (
        material.metadata_json.get("enrichment_status")
        if isinstance(material.metadata_json, dict)
        else "none"
    )
    if enrichment_status != "enriched":
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": (
                    f"Source material '{material_id}' is not enriched "
                    f"(status: {enrichment_status}). "
                    "Enrich it first before generating ideas."
                ),
            },
        )

    job = await run_in_threadpool(
        job_queue.enqueue,
        "generate_ideas",
        project_id=project_id,
        payload={"project_id": project_id, "material_id": material_id},
    )
    return {"success": True, "async": True, "job_id": job["job_id"], "job": job}


@router.post("/api/ideas/generate-ideas-batch")
async def api_generate_ideas_batch(
    request: Request,
    job_queue: Any = Depends(get_job_queue),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    project_id = body.get("project_id")
    if not project_id:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "project_id is required in request body"},
        )
    _require_project_access(request, project_id, "editor")

    job = await run_in_threadpool(
        job_queue.enqueue,
        "generate_ideas",
        project_id=project_id,
        payload={"project_id": project_id},
    )
    return {"success": True, "async": True, "job_id": job["job_id"], "job": job}


@router.post("/api/ideas/ideas")
async def api_create_content_idea(
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Failed to create content idea"}

    def _create_idea():
        project_id = body.get("project_id")
        if not project_id:
            project_id = _default_project_id_for_request(request)
        if not project_id:
            return {"success": False, "error": "project_id is required"}
        _require_project_access(request, project_id, "editor")
        idea = idea_lab.add_content_idea(
            project_id=project_id,
            title=body.get("title", ""),
            hook_angle=body.get("hook_angle", ""),
            target_platforms=body.get("target_platforms"),
            content_pillar=body.get("content_pillar", ""),
            rationale=body.get("rationale", ""),
            suggested_format=body.get("suggested_format", ""),
            source_material_ids=body.get("source_material_ids"),
            tags=body.get("tags"),
            metadata=body.get("metadata"),
        )
        return {"success": True, "idea": idea}

    try:
        return await run_in_threadpool(_create_idea)
    except Exception as e:
        print(f"Create content idea failed: {e}")
        return {"success": False, "error": "Failed to create content idea"}


@router.get("/api/ideas/ideas")
async def api_list_content_ideas(
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    def _list_ideas():
        try:
            project_id = request.query_params.get("project_id")
            if not project_id:
                project_id = _default_project_id_for_request(request)
            if not project_id:
                return {"success": False, "error": "project_id is required"}
            _require_project_access(request, project_id, "viewer")
            status = request.query_params.get("status")
            content_pillar = request.query_params.get("content_pillar")
            limit_str = request.query_params.get("limit")
            limit = int(limit_str) if limit_str else None

            ideas = idea_lab.list_content_ideas(
                project_id=project_id,
                status=status,
                content_pillar=content_pillar,
                limit=limit,
            )
            return {
                "success": True,
                "total": len(ideas),
                "items": [i.to_dict() for i in ideas],
            }
        except Exception as e:
            print(f"List content ideas failed: {e}")
            return {"success": False, "error": "Failed to list content ideas"}

    return await run_in_threadpool(_list_ideas)


@router.get("/api/ideas/ideas/{idea_id}")
async def api_get_content_idea(
    idea_id: str,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        idea = await run_in_threadpool(idea_lab.get_content_idea, idea_id)
        if idea is None:
            return JSONResponse(
                status_code=404, content={"success": False, "error": "Not found"}
            )
        return {"success": True, "idea": idea.to_dict()}
    except Exception as e:
        print(f"Get content idea failed for {idea_id}: {e}")
        return {"success": False, "error": "Failed to load content idea"}


@router.put("/api/ideas/ideas/{idea_id}")
async def api_update_content_idea(
    idea_id: str,
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Invalid JSON body"}

    def _update_idea():
        updated = idea_lab.update_content_idea(idea_id, **body)
        return {"success": True, "idea": updated}

    try:
        return await run_in_threadpool(_update_idea)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})
    except Exception as e:
        print(f"Update content idea failed for {idea_id}: {e}")
        return {"success": False, "error": "Failed to update content idea"}


@router.post("/api/ideas/ideas/{idea_id}/evaluate")
async def api_evaluate_content_idea(
    idea_id: str,
    request: Request,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        body = await request.json()
    except Exception:
        return {"success": False, "error": "Invalid JSON body"}

    def _evaluate_idea():
        updated = idea_lab.evaluate_content_idea(
            idea_id=idea_id,
            new_status=body.get("status", ""),
            evaluation_notes=body.get("evaluation_notes"),
        )
        return {"success": True, "idea": updated}

    try:
        return await run_in_threadpool(_evaluate_idea)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})
    except Exception as e:
        print(f"Evaluate content idea failed for {idea_id}: {e}")
        return {"success": False, "error": "Failed to evaluate content idea"}


@router.post("/api/ideas/ideas/{idea_id}/approve-and-generate")
async def api_approve_and_generate(
    idea_id: str,
    request: Request,
    container: Any = Depends(get_container),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    project_id = body.get("project_id")
    if not project_id:
        # SQLite current-project read -- run off the event loop.
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if not project_id:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "project_id is required"},
        )
    _require_project_access(request, project_id, "editor")

    # Cheap pre-flight (SQLite only) so unknown ideas keep the old 400
    # semantics; the LLM generation itself runs as a queued job.
    idea = await run_in_threadpool(container.idea_lab.get_content_idea, idea_id)
    if idea is None:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": f"Content idea '{idea_id}' not found",
            },
        )

    job = await run_in_threadpool(
        container.job_queue.enqueue,
        "approve_and_generate",
        project_id=project_id,
        payload={"project_id": project_id, "idea_id": idea_id},
    )
    return {"success": True, "async": True, "job_id": job["job_id"], "job": job}


@router.delete("/api/ideas/ideas/{idea_id}")
async def api_delete_content_idea(
    idea_id: str,
    idea_lab: Any = Depends(get_idea_lab),
):
    try:
        deleted = await run_in_threadpool(idea_lab.delete_content_idea, idea_id)
        if not deleted:
            return JSONResponse(
                status_code=404, content={"success": False, "error": "Not found"}
            )
        return {"success": True, "deleted": True}
    except Exception as e:
        print(f"Delete content idea failed for {idea_id}: {e}")
        return {"success": False, "error": "Failed to delete content idea"}


@router.post("/api/ideas/mining/trigger")
async def api_mining_trigger(
    request: Request,
    job_queue: Any = Depends(get_job_queue),
):
    try:
        body = await request.json()
    except Exception:
        body = {}

    project_id = body.get("project_id")
    if not project_id:
        # SQLite current-project read -- run off the event loop.
        project_id = await run_in_threadpool(_default_project_id_for_request, request)
    if not project_id:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "project_id is required"},
        )
    _require_project_access(request, project_id, "editor")

    # Enrichment (URL fetch + LLM) and idea generation (LLM) both run in the
    # worker: enqueue a generate_ideas job with enrich=True.
    job = await run_in_threadpool(
        job_queue.enqueue,
        "generate_ideas",
        project_id=project_id,
        payload={"project_id": project_id, "enrich": True},
    )
    return {"success": True, "async": True, "job_id": job["job_id"], "job": job}
