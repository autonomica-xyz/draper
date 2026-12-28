"""Draper Marketing Pipeline MCP Server.

Exposes the full platform as MCP tools so AI agents can generate, review,
publish, and analyze marketing content without touching the dashboard.

Run:
    python -m mcp_server                          # stdio (default)
    python -m mcp_server --transport streamable-http --port 9000

Environment:
    DRAPER_PROJECT_ID   — default project (optional)
    ANTHROPIC_API_KEY       — for LLM content generation
    TYPEFULLY_API_KEY       — for publishing to Twitter/LinkedIn
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure project root is importable
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv(Path(_PROJECT_ROOT) / ".env")

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer

from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from generator.llm_content_generator import LLMContentGenerator
from mcp_server.long_form_content import content_from_long_form_result
from data.review_models import ReviewAction
from services.project_service import ProjectService
from services.access_control import (
    AccessDeniedError,
    DashboardAccessPolicy,
    Principal,
    cap_role,
    normalize_mcp_scope,
    normalize_role,
    roles_from_projects,
)
from services.content_workflow import ContentWorkflowService
from services.idea_lab import IdeaLabService
from services.job_queue import JobQueueService
from services.media_resolution import carousel_entries, download_carousel_pdf_async
from services.project_context import ProjectContextService
from services.publishing_service import ProjectPublishingService
from services.reply_import import import_feedback_log as _import_feedback_log
from services.reply_import import import_reply_targets as _import_reply_targets
from services.reply_service import ReplyService
from services.reply_targeting import ReplyTargetingService
from services.approval_digest import ApprovalDigestService
from services.scheduled_reconciler import ScheduledReviewReconciler
from services.review_workflow_service import (
    ReviewTransitionError,
    ReviewWorkflowService,
)

# ---------------------------------------------------------------------------
# Bootstrap service layer
# ---------------------------------------------------------------------------
# Event-loop note: sync ``def`` tools below (the majority) already run on
# worker threads -- the MCP framework executes non-async tool functions via
# ``anyio.to_thread.run_sync`` (see mcp.server.mcpserver.utilities.func_metadata).
# Only ``async def`` tools need explicit ``asyncio.to_thread`` wrapping for
# their sync I/O (request_fix, download_gamma_export).
DATA_DIR = Path(os.environ.get("DRAPER_DATA_DIR", Path(_PROJECT_ROOT) / "data"))
STORE = SQLiteStore(data_dir=str(DATA_DIR))
PROJECT_MANAGER = ProjectService(data_dir=str(DATA_DIR))
FEEDBACK_MANAGER = FeedbackManager(data_dir=str(DATA_DIR))
PROJECT_CONTEXT = ProjectContextService(PROJECT_MANAGER)
PUBLISHING_SERVICE = ProjectPublishingService(
    PROJECT_MANAGER,
    data_dir=str(DATA_DIR),
    project_context=PROJECT_CONTEXT,
)
IDEA_LAB = IdeaLabService(STORE)
JOB_QUEUE = JobQueueService(STORE)
WORKFLOW = ContentWorkflowService(
    feedback_manager=FEEDBACK_MANAGER,
    project_context=PROJECT_CONTEXT,
    publishing_service=PUBLISHING_SERVICE,
)
REVIEW_WORKFLOW = ReviewWorkflowService(
    feedback_manager=FEEDBACK_MANAGER,
    project_context=PROJECT_CONTEXT,
    publishing_service=PUBLISHING_SERVICE,
)
REPLY_SERVICE = ReplyService(
    feedback_manager=FEEDBACK_MANAGER,
    review_workflow=REVIEW_WORKFLOW,
    project_manager=PROJECT_MANAGER,
    store=STORE,
    publishing_service=PUBLISHING_SERVICE,
)
from services.quote_service import QuoteService
from services.reply_handoff import ReplyHandoffService

QUOTE_SERVICE = QuoteService(
    feedback_manager=FEEDBACK_MANAGER,
    project_manager=PROJECT_MANAGER,
    store=STORE,
)
HANDOFF_SERVICE = ReplyHandoffService(
    store=STORE,
    project_manager=PROJECT_MANAGER,
    feedback_manager=FEEDBACK_MANAGER,
    publishing_service=PUBLISHING_SERVICE,
)
REPLY_TARGETING = ReplyTargetingService(project_manager=PROJECT_MANAGER, store=STORE)
DIGEST_SERVICE = ApprovalDigestService(
    project_manager=PROJECT_MANAGER,
    store=STORE,
    feedback_manager=FEEDBACK_MANAGER,
)
SCHEDULED_RECONCILER = ScheduledReviewReconciler(
    feedback_manager=FEEDBACK_MANAGER,
    project_manager=PROJECT_MANAGER,
    store=STORE,
)
from services.postiz_service import PostizPublishError, PostizService

POSTIZ_SERVICE = PostizService(
    project_manager=PROJECT_MANAGER,
    store=STORE,
    feedback_manager=FEEDBACK_MANAGER,
)
MCP_ACCESS_POLICY = DashboardAccessPolicy(
    host=os.environ.get("DRAPER_MCP_HOST", "127.0.0.1"),
    token=os.environ.get("DRAPER_MCP_ADMIN_TOKEN") or None,
    require_auth=True,
)

# Ideas-only MCP surface for Idea Lab agents / Cursor connectors.
IDEAS_MCP_TOOLS = frozenset(
    {
        "list_projects",
        "get_current_project",
        "add_source_material",
        "list_source_materials",
        "get_source_material",
        "enrich_source_material",
        "enrich_all_materials",
        "generate_ideas",
        "trigger_idea_mining",
        "list_content_ideas",
        "get_content_idea",
        "evaluate_idea",
        "import_gsc_opportunities",
        "list_gsc_opportunities",
    }
)

# Draft-only agents may mine ideas, create drafts, and approve without publishing.
DRAFT_ONLY_MCP_TOOLS = frozenset(
    set(IDEAS_MCP_TOOLS)
    | {
        "set_current_project",
        "generate_content",
        "generate_long_form",
        "create_review",
        "list_content",
        "get_content",
        "approve_content",
        "decline_content",
        "request_fix",
        "attach_media",
        "add_content_idea",
        "approve_and_generate_from_idea",
        "get_truth_locks",
        "run_truth_lint",
        "get_platform_constraints",
        "get_approval_digest",
        "create_reply_draft",
        "list_replies",
        "create_quote_draft",
        "list_quotes",
        "list_handoff_queue",
        "unquarantine_content",
        "get_weekly_approval_pack",
        "get_audit_log",
        "compile_cowrite",
        "get_funnel_rankings",
    }
)

def _tool_allowlist_for_principal(principal: Principal):
    """Return allowed tool names for a principal, or None if unrestricted by scope."""
    if principal.is_admin:
        return None
    scope = normalize_mcp_scope(getattr(principal, "mcp_scope", "full"))
    if scope == "ideas":
        return set(IDEAS_MCP_TOOLS)
    if scope == "draft-only":
        return set(DRAFT_ONLY_MCP_TOOLS)
    return None


def _assert_mcp_tool_allowed(tool_name: str) -> None:
    allow = _tool_allowlist_for_principal(_current_mcp_principal())
    if allow is not None and tool_name not in allow:
        raise AccessDeniedError(f"MCP tool '{tool_name}' is not allowed for this token scope")


class DraperMCPTokenVerifier:
    """Accept environment admin tokens and project-scoped MCP tokens."""

    async def verify_token(self, token: str) -> AccessToken | None:
        # _authenticate_mcp_token reads access tokens / MCP configs from
        # SQLite -- run it off the event loop.
        principal = await asyncio.to_thread(_authenticate_mcp_token, token)
        if not principal:
            return None
        scopes = ["mcp:admin", "mcp:project"] if principal.is_admin else ["mcp:project"]
        return AccessToken(
            token=token,
            client_id=principal.token_id,
            scopes=scopes,
            subject=principal.label,
            claims={
                "token_id": principal.token_id,
                "label": principal.label,
                "is_admin": principal.is_admin,
                "project_roles": principal.project_roles,
                "mcp_enabled": principal.mcp_enabled,
                "mcp_scope": normalize_mcp_scope(getattr(principal, "mcp_scope", "full")),
                "token_prefix": principal.token_prefix,
            },
        )


def _authenticate_mcp_token(token: str) -> Optional[Principal]:
    """Authenticate a bearer token for streamable HTTP MCP."""
    env_mcp_token = os.environ.get("DRAPER_MCP_TOKEN", "").strip()
    if env_mcp_token and os.environ.get("DRAPER_MCP_PROJECT_ID"):
        import secrets as _secrets

        if _secrets.compare_digest(token, env_mcp_token):
            project_ids = [
                item.strip()
                for item in os.environ.get("DRAPER_MCP_PROJECT_ID", "").split(",")
                if item.strip()
            ]
            role = normalize_role(os.environ.get("DRAPER_MCP_ROLE", "editor"))
            return Principal(
                token_id="env-mcp-project",
                label="Environment MCP project token",
                project_roles=roles_from_projects(project_ids, role),
                mcp_enabled=True,
                mcp_scope=normalize_mcp_scope(os.environ.get("DRAPER_MCP_SCOPE", "full")),
                token_prefix="env-mcp",
            )

    principal = MCP_ACCESS_POLICY.authenticate(token, STORE)
    if not principal:
        return None
    if principal.is_admin:
        return principal
    if not principal.mcp_enabled:
        return None

    enabled_roles = {}
    for project_id, role in principal.project_roles.items():
        config = STORE.get_project_mcp_config(project_id)
        if config.get("enabled"):
            enabled_roles[project_id] = cap_role(role, config.get("max_role", "viewer"))
    if not enabled_roles:
        return None
    principal.project_roles = enabled_roles
    return principal


def _principal_from_access_token(token: AccessToken) -> Principal:
    claims = token.claims or {}
    return Principal(
        token_id=str(claims.get("token_id") or token.client_id),
        label=str(claims.get("label") or token.subject or "MCP caller"),
        is_admin=bool(claims.get("is_admin")),
        project_roles={
            str(project_id): normalize_role(str(role))
            for project_id, role in (claims.get("project_roles") or {}).items()
        },
        mcp_enabled=bool(claims.get("mcp_enabled")),
        mcp_scope=normalize_mcp_scope(claims.get("mcp_scope", "full")),
        token_prefix=str(claims.get("token_prefix") or ""),
    )


def _current_mcp_principal() -> Principal:
    """Return the request principal, falling back to local stdio scope."""
    token = get_access_token()
    if token:
        return _principal_from_access_token(token)

    project_ids = [
        item.strip()
        for item in os.environ.get("DRAPER_MCP_PROJECT_ID", "").split(",")
        if item.strip()
    ]
    if project_ids:
        return Principal(
            token_id="local-mcp-project",
            label="Local MCP project scope",
            project_roles=roles_from_projects(
                project_ids,
                os.environ.get("DRAPER_MCP_ROLE", "editor"),
            ),
            mcp_enabled=True,
            mcp_scope=normalize_mcp_scope(os.environ.get("DRAPER_MCP_SCOPE", "full")),
        )
    return Principal(
        token_id="local-mcp-admin",
        label="Local MCP stdio",
        is_admin=True,
        mcp_enabled=True,
        mcp_scope="full",
    )


def _check_mcp_project(project_id: str, required_role: str, tool_name: str) -> None:
    principal = _current_mcp_principal()
    _assert_mcp_tool_allowed(tool_name)
    principal.require_project_role(project_id, required_role)
    if principal.is_admin:
        return
    config = STORE.get_project_mcp_config(project_id)
    if not config.get("enabled"):
        raise AccessDeniedError("MCP is not enabled for this project")
    allowed_tools = set(config.get("allowed_tools") or [])
    scope_allow = _tool_allowlist_for_principal(principal)
    if scope_allow is not None:
        allowed_tools = allowed_tools & scope_allow if allowed_tools else set(scope_allow)
    if allowed_tools and tool_name not in allowed_tools:
        raise AccessDeniedError(f"MCP tool '{tool_name}' is not enabled for this project")


def _record_project_id(record: Optional[Dict]) -> Optional[str]:
    if not record:
        return None
    return record.get("project_id") or (record.get("post_data") or {}).get("project_id")


def _check_review_access(review_id: str, required_role: str, tool_name: str) -> Dict:
    record = FEEDBACK_MANAGER._load_review_record(review_id)
    if not record:
        raise ValueError(f"Content not found: {review_id}")
    project_id = _record_project_id(record)
    if not project_id:
        raise AccessDeniedError("Content has no project_id")
    _check_mcp_project(project_id, required_role, tool_name)
    return record


def _check_source_material_access(material_id: str, required_role: str, tool_name: str):
    material = IDEA_LAB.get_source_material(material_id)
    if not material:
        raise ValueError(f"Source material not found: {material_id}")
    _check_mcp_project(material.project_id, required_role, tool_name)
    return material


def _check_content_idea_access(idea_id: str, required_role: str, tool_name: str):
    idea = IDEA_LAB.get_content_idea(idea_id)
    if not idea:
        raise ValueError(f"Content idea not found: {idea_id}")
    _check_mcp_project(idea.project_id, required_role, tool_name)
    return idea


def _check_job_access(job_id: str, required_role: str, tool_name: str) -> Dict:
    record = STORE.get_job_record(job_id)
    if not record:
        raise ValueError(f"Job not found: {job_id}")
    project_id = record.get("project_id")
    if project_id:
        _check_mcp_project(project_id, required_role, tool_name)
    elif not _current_mcp_principal().is_admin:
        raise AccessDeniedError("Project-scoped MCP callers cannot access global jobs")
    return record


def _lookup_project(project_ref: Optional[str]):
    """Resolve a canonical project id or a human-readable slug."""
    if not project_ref:
        return None
    project = PROJECT_MANAGER.get_project(project_ref)
    if project:
        return project
    getter = getattr(PROJECT_MANAGER, "get_project_by_slug", None)
    if callable(getter):
        project = getter(project_ref)
        if project:
            return project
    return None


def _principal_allows_project(principal: Principal, project) -> bool:
    if principal.is_admin:
        return True
    allowed = set(principal.project_ids)
    if project.project_id in allowed:
        return True
    slug = getattr(project, "slug", "") or ""
    return bool(slug) and slug in allowed


def _resolve_in_scope_current_project(
    principal: Optional[Principal] = None,
    project_id: Optional[str] = None,
):
    """Resolve a project without leaking out-of-scope ids to scoped tokens.

    Order for scoped principals:
    1. Explicit ``project_id`` (must be in scope)
    2. ``DRAPER_PROJECT_ID`` env when in scope
    3. Per-token persisted selection (``mcp_current_project:{token_id}``)
    4. Global current project only if it is in scope
    5. First in-scope project id (sorted), or None
    """
    principal = principal or _current_mcp_principal()

    if project_id:
        p = _lookup_project(project_id)
        if not p:
            return None
        if not _principal_allows_project(principal, p):
            raise AccessDeniedError(
                f"Forbidden: project '{project_id}' is outside this token's scope"
            )
        return p

    env_id = os.environ.get("DRAPER_PROJECT_ID")
    if env_id:
        p = _lookup_project(env_id)
        if p and (principal.is_admin or _principal_allows_project(principal, p)):
            return p

    if principal.is_admin:
        return PROJECT_MANAGER.get_current_project()

    allowed = set(principal.project_ids)
    if not allowed:
        return None

    preferred = STORE.get_mcp_current_project_id(principal.token_id)
    if preferred and preferred in allowed:
        p = PROJECT_MANAGER.get_project(preferred)
        if p:
            return p

    global_current = PROJECT_MANAGER.get_current_project()
    if global_current and global_current.project_id in allowed:
        return global_current

    # Default to the first in-scope project (principal.project_ids is sorted).
    return PROJECT_MANAGER.get_project(principal.project_ids[0])


def _get_project(project_id: Optional[str] = None):
    """Resolve a project, falling back to env var then current selection."""
    return _resolve_in_scope_current_project(project_id=project_id)


def _require_project(
    project_id: Optional[str] = None,
    required_role: str = "viewer",
    tool_name: str = "",
) -> str:
    """Return a project_id string or raise with a helpful message."""
    principal = _current_mcp_principal()
    p = _resolve_in_scope_current_project(principal, project_id=project_id)
    if not p:
        if principal.is_admin:
            raise ValueError(
                "No project selected. Pass project_id, call set_current_project, "
                "or set DRAPER_PROJECT_ID."
            )
        raise ValueError(
            "No in-scope project available for this token. Pass project_id or "
            "call set_current_project with a project from list_projects."
        )
    _check_mcp_project(p.project_id, required_role, tool_name)
    return p.project_id


def _safe(obj) -> Any:
    """Make objects JSON-serialisable."""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "__dict__"):
        return str(obj)
    return obj


def _require_mcp_admin(tool_name: str = "") -> None:
    if tool_name:
        _assert_mcp_tool_allowed(tool_name)
    if not _current_mcp_principal().is_admin:
        raise AccessDeniedError("Admin MCP access required")


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------
mcp = MCPServer(
    "Draper Marketing Pipeline",
    token_verifier=DraperMCPTokenVerifier(),
    auth=AuthSettings(
        issuer_url=os.environ.get("DRAPER_MCP_ISSUER_URL", "http://127.0.0.1:9000"),
        resource_server_url=os.environ.get("DRAPER_MCP_RESOURCE_URL", "http://127.0.0.1:9000/mcp"),
        required_scopes=["mcp:project"],
    ),
    instructions=(
        "You are an agent operating a marketing content pipeline. "
        "You can create and manage projects, generate social media content, "
        "review and approve it, publish to platforms (Twitter/LinkedIn via "
        "Typefully, Nostr), manage source materials and content ideas, "
        "trigger mining for new ideas, and view analytics. "
        "Most operations require a project_id — if none is given the "
        "current project is used."
    ),
)

_orig_list_tools = mcp.list_tools
_orig_call_tool = mcp.call_tool


async def _scoped_list_tools():
    tools = await _orig_list_tools()
    allow = _tool_allowlist_for_principal(_current_mcp_principal())
    if allow is None:
        return tools
    return [tool for tool in tools if tool.name in allow]


async def _scoped_call_tool(name, arguments, context=None):
    _assert_mcp_tool_allowed(name)
    from services.audit_log import actor_from_principal, set_audit_actor

    set_audit_actor(actor_from_principal(_current_mcp_principal(), transport="header"))
    return await _orig_call_tool(name, arguments, context)


mcp.list_tools = _scoped_list_tools
mcp.call_tool = _scoped_call_tool


# ===================================================================
# PROJECT TOOLS
# ===================================================================


@mcp.tool()
def list_projects() -> Dict:
    """List all marketing projects.

    Returns an array of project objects with id, name, and description.
    Use this to discover which projects exist before operating on one.
    """
    _assert_mcp_tool_allowed("list_projects")
    projects = PROJECT_MANAGER.list_projects()
    principal = _current_mcp_principal()
    if not principal.is_admin:
        allowed = set(principal.project_ids)
        projects = [project for project in projects if project.project_id in allowed]
    items = [
        {
            "project_id": p.project_id,
            "name": p.name,
            "slug": getattr(p, "slug", ""),
            "description": getattr(p, "description", ""),
        }
        for p in projects
    ]
    return {"count": len(items), "items": items}


@mcp.tool()
def get_current_project() -> Optional[Dict]:
    """Get the currently selected project.

    Returns the project that all operations default to when project_id
    is not specified. Scoped tokens never resolve to an out-of-scope
    project; they default to the first in-scope project when unset.
    Returns a clear message dict when the token has no in-scope projects.
    """
    principal = _current_mcp_principal()
    _assert_mcp_tool_allowed("get_current_project")
    p = _resolve_in_scope_current_project(principal)
    if not p:
        return {
            "project_id": None,
            "message": (
                "No in-scope project available for this token. "
                "Pass project_id or call set_current_project with a project "
                "from list_projects."
            ),
        }
    if not principal.is_admin:
        # In-scope by construction; still enforce MCP enablement / tool allowlist.
        _check_mcp_project(p.project_id, "viewer", "get_current_project")
    return {
        "project_id": p.project_id,
        "name": p.name,
        "slug": getattr(p, "slug", ""),
        "description": getattr(p, "description", ""),
    }


@mcp.tool()
def set_current_project(project_id: str) -> Dict:
    """Set the active project for subsequent operations.

    Admin tokens update the global current project. Scoped tokens persist
    the selection per token/session and may only choose in-scope projects.

    Args:
        project_id: The project to make active (from list_projects).
    """
    principal = _current_mcp_principal()
    _assert_mcp_tool_allowed("set_current_project")
    p = _lookup_project(project_id)
    if not p:
        raise ValueError(f"Project not found: {project_id}")
    project_id = p.project_id
    if principal.is_admin:
        PROJECT_MANAGER.set_current_project(project_id)
        return {"success": True, "project_id": project_id, "name": p.name, "scope": "global"}

    principal.require_project_role(project_id, "viewer")
    config = STORE.get_project_mcp_config(project_id)
    if not config.get("enabled"):
        raise AccessDeniedError("MCP is not enabled for this project")
    STORE.set_mcp_current_project_id(principal.token_id, project_id)
    return {
        "success": True,
        "project_id": project_id,
        "name": p.name,
        "scope": "token",
        "token_id": principal.token_id,
    }


@mcp.tool()
def create_project(name: str, description: str = "") -> Dict:
    """Create a new marketing project.

    Args:
        name: Human-readable project name (e.g. "Acme Corp").
        description: Optional project description.
    """
    _require_mcp_admin()
    p = PROJECT_MANAGER.create_project(name=name, description=description)
    return {"success": True, "project_id": p.project_id, "name": p.name}


@mcp.tool()
def delete_project(project_id: str) -> Dict:
    """Delete a project and all its data.

    Args:
        project_id: The project to delete.
    """
    _require_mcp_admin()
    ok = PROJECT_MANAGER.delete_project(project_id, confirm=True)
    if not ok:
        raise ValueError(f"Project not found: {project_id}")
    return {"success": True, "deleted": project_id}


# ===================================================================
# CONTENT GENERATION TOOLS
# ===================================================================


@mcp.tool()
def generate_content(
    project_id: Optional[str] = None,
    count: int = 3,
    platform: Optional[str] = None,
    content_type: Optional[str] = None,
    priority: Optional[str] = None,
) -> Dict:
    """Generate marketing content using the configured LLM.

    Content is added to the review pipeline in 'pending_review' status.
    Use list_content to see it, then approve or decline.

    Args:
        project_id: Target project (defaults to current).
        count: Number of posts to generate (1-25, default 3).
        platform: Restrict to 'twitter' or 'linkedin'. Both if omitted.
        content_type: Optional type hint (post, thread, carousel).
        priority: Optional priority. Use ``launch`` to bypass daily queue caps.
    """
    pid = _require_project(project_id, "editor", "generate_content")
    count = max(1, min(25, count))
    platforms = [platform] if platform else None

    from services.generation_pipeline import (
        GenerationPipeline,
        default_critic_from_env,
        default_writer_from_generator,
        two_pass_enabled,
    )

    if two_pass_enabled(PROJECT_MANAGER, pid):
        try:
            generator = LLMContentGenerator(project=PROJECT_MANAGER.get_project(pid))
            materials = STORE.list_source_material_records(project_id=pid) or []
            pipeline = GenerationPipeline(
                store=STORE,
                project_manager=PROJECT_MANAGER,
                feedback_manager=FEEDBACK_MANAGER,
                writer=default_writer_from_generator(generator),
                critic=default_critic_from_env(),
            )
            review_ids = []
            quarantined = []
            warning = None
            chosen_platform = (platforms or ["twitter"])[0]
            for _ in range(count):
                result = pipeline.run(
                    pid,
                    platform=chosen_platform,
                    content_type=content_type or "post",
                    source_material=materials,
                    channel="MCP",
                )
                warning = result.get("warning") or warning
                if result.get("success") and result.get("review_id"):
                    review_ids.append(result["review_id"])
                elif result.get("quarantined"):
                    quarantined.append(result.get("review_id"))
            return {
                "success": True,
                "count": len(review_ids),
                "review_ids": review_ids,
                "quarantined": quarantined,
                "pipeline": "two_pass",
                "warning": warning,
            }
        except Exception as e:
            print(f"MCP two-pass generation failed: {e}")
            return {"success": False, "error": "Generation failed"}

    try:
        generator = LLMContentGenerator(project=PROJECT_MANAGER.get_project(pid))
        batch = generator.generate_batch(count=count, platforms=platforms)
        posts = batch.get("posts", []) if isinstance(batch, dict) else batch
    except Exception as e:
        print(f"MCP generation failed: {e}")
        return {"success": False, "error": "Generation failed"}

    review_ids = []
    for post in posts:
        post["project_id"] = pid
        if content_type:
            post["content_type"] = content_type
        if priority:
            post["priority"] = priority
        record = FEEDBACK_MANAGER.post_content_for_review(post, "MCP")
        review_ids.append(record.get("review_id"))

    return {
        "success": True,
        "count": len(posts),
        "review_ids": review_ids,
    }


@mcp.tool()
def generate_long_form(
    project_id: Optional[str] = None,
    format: str = "blog",
    topic: Optional[str] = None,
    mode: str = "",
    human_intro: str = "",
    human_take: str = "",
    include_promo: bool = True,
) -> Dict:
    """Generate long-form marketing content (blog, email, landing page, etc).

    Args:
        project_id: Target project.
        format: One of: blog, email, landing_page, press_release, case_study.
        topic: Optional topic/focus for the content.
        mode: Set to ``co_write`` for owned-channel sourced briefs + HTML.
        human_intro: Optional filled human intro for co_write compilation.
        human_take: Optional filled human take for co_write compilation.
        include_promo: When co_write, also emit X quote/thread promo atoms.
    """
    pid = _require_project(project_id, "editor", "generate_long_form")
    if str(mode or "").strip().lower() == "co_write":
        from services.co_write import CoWriteService

        result = CoWriteService(STORE, project_manager=PROJECT_MANAGER).generate(
            pid,
            topic=topic or "",
            format=format or "newsletter",
            human_intro=human_intro,
            human_take=human_take,
            include_promo=include_promo,
        )
        post = {
            "project_id": pid,
            "platform": "long_form",
            "content_type": format or "newsletter",
            "content": result.get("html") or "",
            "rationale": result.get("rationale") or "",
            "source_citations": result.get("source_citations") or [],
            "co_write": {
                "brief": result.get("brief"),
                "promo_atoms": result.get("promo_atoms"),
                "dropped_urls": result.get("dropped_urls"),
            },
        }
        record = FEEDBACK_MANAGER.post_content_for_review(post, "MCP")
        result["review_id"] = record.get("review_id")
        result["rationale"] = record.get("rationale")
        result["source_citations"] = record.get("source_citations")
        return result
    generator = LLMContentGenerator(project=PROJECT_MANAGER.get_project(pid))

    format_map = {
        "blog": generator.generate_blog_post,
        "email": generator.generate_email_newsletter,
        "landing_page": generator.generate_landing_page,
        "press_release": generator.generate_press_release,
        "case_study": generator.generate_case_study,
    }

    fn = format_map.get(format)
    if not fn:
        return {
            "success": False,
            "error": f"Unknown format '{format}'. Use: {', '.join(format_map)}",
        }

    try:
        result = fn(topic=topic) if topic else fn()
        content = content_from_long_form_result(result)
        if not content.strip():
            return {
                "success": False,
                "error": "Long-form generator returned empty content",
            }
    except Exception as e:
        print(f"MCP long-form generation failed: {e}")
        return {"success": False, "error": "Generation failed"}

    post = {
        "project_id": pid,
        "platform": "long_form",
        "content_type": format,
        "content": content,
    }
    record = FEEDBACK_MANAGER.post_content_for_review(post, "MCP")

    return {
        "success": True,
        "review_id": record.get("review_id"),
        "format": format,
        "content_length": len(content),
    }


# ===================================================================
# CONTENT PIPELINE TOOLS
# ===================================================================


@mcp.tool()
def list_content(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List content items in the review pipeline.

    Args:
        project_id: Target project.
        status: Filter by status. One of: pending_review, approved,
                scheduled, needs_work, declined. Returns all if omitted.
        limit: Max items to return (default 20).
    """
    pid = _require_project(project_id, "viewer", "list_content")
    reviews = FEEDBACK_MANAGER._load_reviews()

    items = []
    for rid, rec in reviews.items():
        rec_project = rec.get("project_id") or rec.get("post_data", {}).get("project_id")
        if rec_project and rec_project != pid:
            continue
        rec_status = rec.get("status", "unknown")
        if status:
            if rec_status != status:
                continue
        elif rec_status == "quarantined":
            continue
        items.append(
            {
                "review_id": rid,
                "status": rec.get("status", "unknown"),
                "platform": rec.get("post_data", {}).get("platform", ""),
                "content_type": rec.get("post_data", {}).get("content_type", "post"),
                "content_preview": (rec.get("post_data", {}).get("content", "")[:200]),
                "created_at": rec.get("created_at", ""),
            }
        )
        if len(items) >= limit:
            break

    return {"count": len(items), "items": items}


@mcp.tool()
def get_content(review_id: str) -> Dict:
    """Get full details of a content item in the pipeline.

    Args:
        review_id: The review ID (ISO timestamp format).
    """
    record = _check_review_access(review_id, "viewer", "get_content")
    return record


@mcp.tool()
def create_review(
    content: str,
    project_id: Optional[str] = None,
    platform: str = "twitter",
    content_type: str = "post",
    priority: Optional[str] = None,
    lint_mode: Optional[str] = None,
    scheduled_date: Optional[str] = None,
    publish_at: Optional[str] = None,
    quote_post_url: Optional[str] = None,
    quote_angle: Optional[str] = None,
) -> Dict:
    """Create a review draft after running the universal pre-publish gate.

    Hard-fails with structured violation codes when the copy is empty,
    contains LLM failure markers, placeholders, raw JSON, or other gate
    violations. Does not schedule or publish.

    Args:
        content: Draft post copy.
        project_id: Target project id or slug.
        platform: twitter/x or linkedin.
        content_type: post, thread, reply, quote, etc.
        priority: Optional ``launch`` priority.
        lint_mode: promo, market_commentary, quote, or reply.
        scheduled_date: Rejected for draft-only tokens; ignored otherwise
            because create_review never schedules.
        publish_at: Alias rejected the same way as scheduled_date.
    """
    _enforce_draft_only_no_schedule(scheduled_date=scheduled_date, publish_at=publish_at)
    pid = _require_project(project_id, "editor", "create_review")
    post = {
        "project_id": pid,
        "platform": platform,
        "content_type": content_type,
        "content": content,
    }
    if priority:
        post["priority"] = priority
    if lint_mode:
        post["lint_mode"] = lint_mode
    if str(content_type or "").strip().lower() == "quote" or quote_post_url:
        created = QUOTE_SERVICE.create_quote(
            pid,
            content,
            quote_post_url or "",
            quote_angle=quote_angle or "",
            platform=platform,
            channel="MCP",
        )
        if created.get("success") and priority and created.get("review_id"):
            record = FEEDBACK_MANAGER._load_review_record(created["review_id"])
            if record is not None:
                record["priority"] = priority
                STORE.save_review_record(record)
        return created
    from services.publish_safety import evaluate_publish_safety

    probe = {"project_id": pid, "post_data": post, "priority": priority}
    safety = evaluate_publish_safety(probe, store=STORE, platform=platform, verify_urls=False)
    if not safety.get("ok"):
        return {
            "success": False,
            "error": safety.get("reason"),
            "code": safety.get("code"),
            "gate": safety.get("gate"),
            "truth_lint": safety.get("truth_lint"),
        }
    record = FEEDBACK_MANAGER.post_content_for_review(post, "MCP")
    return {
        "success": True,
        "review_id": record.get("review_id"),
        "status": record.get("status"),
        "gate": record.get("pre_publish_gate"),
        "truth_lint": record.get("truth_lint"),
    }


def _mcp_scope() -> str:
    return normalize_mcp_scope(getattr(_current_mcp_principal(), "mcp_scope", "full"))


def _enforce_draft_only_no_schedule(
    *,
    publish: Optional[bool] = None,
    scheduled_date: Optional[str] = None,
    scheduled_at: Optional[str] = None,
    publish_at: Optional[str] = None,
    use_next_slot: bool = False,
) -> None:
    if _mcp_scope() != "draft-only":
        return
    if publish is True:
        raise AccessDeniedError("draft-only tokens cannot schedule or publish")
    if scheduled_date or scheduled_at or publish_at or use_next_slot:
        raise AccessDeniedError(
            "draft-only tokens cannot set publish_at, scheduled_date, or use_next_slot"
        )


def _resolve_approve_publish_default(record: Dict, publish: Optional[bool]) -> bool:
    """Approve never auto-schedules unless publish=True is explicit."""
    if _mcp_scope() == "draft-only":
        return False
    return bool(publish) is True


@mcp.tool()
def approve_content(
    review_id: str,
    feedback: str = "",
    scheduled_date: Optional[str] = None,
    publish: Optional[bool] = None,
    use_next_slot: bool = False,
    publish_at: Optional[str] = None,
) -> Dict:
    """Approve content and optionally schedule it for publishing.

    ``publish=True`` schedules, and omitted/``publish=False`` always approves
    without scheduling. Scheduling requires ``scheduled_date`` (or
    ``publish_at``) or explicit ``use_next_slot=True``. Use ``publish_content``
    later to push approve-only items to a provider.

    Args:
        review_id: The content to approve.
        feedback: Optional approval note.
        scheduled_date: ISO datetime for scheduling.
        publish: Explicit scheduling behavior. Defaults to approve-only.
        use_next_slot: When publishing, take Typefully's next free slot.
        publish_at: Alias for scheduled_date.
    """
    required_role = "editor" if _mcp_scope() == "draft-only" else "publisher"
    record = _check_review_access(review_id, required_role, "approve_content")
    scheduled_date = scheduled_date or publish_at
    _enforce_draft_only_no_schedule(
        publish=publish,
        scheduled_date=scheduled_date,
        publish_at=publish_at,
        use_next_slot=use_next_slot,
    )
    should_publish = _resolve_approve_publish_default(record, publish)

    try:
        approved = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.APPROVE,
            feedback=feedback,
        )
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}

    if not should_publish:
        return {
            "success": True,
            "review_id": review_id,
            "status": approved.status.value,
            "scheduling": {"scheduled": False, "skipped": "publish=false"},
        }

    try:
        scheduled = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.SCHEDULE,
            feedback=feedback or "Approved and scheduled",
            scheduled_date=scheduled_date,
            use_next_slot=use_next_slot,
        )
    except ReviewTransitionError as e:
        return {
            "success": True,
            "review_id": review_id,
            "status": approved.status.value,
            "scheduling": {"scheduled": False, "error": e.message, "code": e.code},
        }

    return {
        "success": True,
        "review_id": review_id,
        "status": scheduled.status.value,
        "scheduling": {
            "scheduled": True,
            "provider": scheduled.raw.get("published_via"),
            "draft_url": scheduled.raw.get("draft_url"),
            "draft_id": scheduled.raw.get("draft_id"),
        },
    }


@mcp.tool()
def decline_content(
    review_id: str,
    feedback: str = "",
    tags: Optional[List[str]] = None,
) -> Dict:
    """Decline (reject) content in the pipeline.

    Args:
        review_id: The content to decline.
        feedback: Reason for declining.
        tags: Negative feedback tags (e.g. ['too_generic', 'weak_hook']).
    """
    _check_review_access(review_id, "editor", "decline_content")

    try:
        record = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.DECLINE,
            feedback=feedback,
            explicit_tags=",".join(tags) if tags else "",
        )
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}

    return {"success": True, "review_id": review_id, "status": record.status.value}


@mcp.tool()
async def request_fix(
    review_id: str,
    feedback: str = "",
    tags: Optional[List[str]] = None,
    unschedule_first: bool = False,
    in_place: bool = False,
    content: Optional[str] = None,
) -> Dict:
    """Mark content as needing work and auto-fix it via LLM.

    The content is sent back through the LLM with the feedback, then
    returned to pending_review status.

    Scheduled items are never silently reset. Pass ``unschedule_first=True``
    to delete the downstream Typefully draft first, or ``in_place=True`` to
    keep the slot and patch the existing draft.

    Args:
        review_id: The content to fix.
        feedback: What to fix.
        tags: Feedback tags (e.g. ['too_long', 'tone_off']).
        unschedule_first: Atomically unschedule a scheduled item before fixing.
        in_place: Update a scheduled item without dropping its slot.
        content: Replacement copy for the in-place path.
    """

    def _needs_work():
        record = _check_review_access(review_id, "editor", "request_fix")
        if record.get("status") == "scheduled":
            prepared = REVIEW_WORKFLOW.prepare_scheduled_fix(
                review_id,
                unschedule_first=unschedule_first,
                in_place=in_place,
                content=content,
            )
            if prepared.get("action") == "in_place":
                return {"job_id": None, "in_place": True, "status": "scheduled"}
        REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.NEEDS_WORK,
            feedback=feedback,
            explicit_tags=",".join(tags) if tags else "",
        )
        return REVIEW_WORKFLOW.apply_auto_fix(review_id, feedback=feedback, job_queue=JOB_QUEUE)

    try:
        # SQLite access checks + transitions + enqueue run off the event loop
        # (asyncio.to_thread copies the contextvars-backed MCP principal).
        job = await asyncio.to_thread(_needs_work)
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}
    except Exception as e:
        print(f"MCP auto-fix failed for {review_id}: {e}")
        return {"success": False, "error": "Auto-fix failed"}

    if job.get("in_place"):
        return {
            "success": True,
            "review_id": review_id,
            "status": "scheduled",
            "in_place": True,
        }

    return {
        "success": True,
        "review_id": review_id,
        "auto_fix_status": "queued",
        "job_id": job["job_id"],
    }


@mcp.tool()
def attach_media(review_id: str, media: Dict) -> Dict:
    """Attach or update media metadata on a review record.

    Does NOT change the review status. Media is merged into the record's
    ``media`` dict. For LinkedIn teach carousels attach a ``carousels`` entry
    with ``generation_id`` / ``export_url`` / ``pdf_path`` so the publish path
    can attach a single PDF document in Typefully (never N loose PNGs).

    Args:
        review_id: The content to update.
        media: Media dict merged into the record's media, e.g.
            {"carousels": [{"type": "carousel", "generation_id": "...",
            "export_url": "...", "pdf_path": "..."}]}.
    """
    _check_review_access(review_id, "editor", "attach_media")
    if not isinstance(media, dict) or not media:
        return {"success": False, "error": "media must be a non-empty dict"}

    try:
        record = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.ATTACH_MEDIA,
            media=media,
        )
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}

    return {
        "success": True,
        "review_id": review_id,
        "media": record.raw.get("media"),
    }


@mcp.tool()
async def download_gamma_export(review_id: str) -> Dict:
    """Download the Gamma export for a review's carousel media onto disk.

    Prefers the PDF export, archived at
    data/media/carousels/{generation_id}/{generation_id}.pdf, so LinkedIn
    carousels publish as one PDF document post. Falls back to extracting PNG
    card images only when no PDF export is available (LinkedIn publish still
    refuses to attach loose PNGs). Attaches the local path(s) to the record.

    Args:
        review_id: The content whose carousel should be archived.
    """
    record = await asyncio.to_thread(
        _check_review_access, review_id, "editor", "download_gamma_export"
    )

    entries = carousel_entries(record.get("media"))
    entry = next((e for e in entries if e.get("export_url") and e.get("generation_id")), None)
    if entry is None:
        return {
            "success": False,
            "error": "Review has no carousel media with export_url and generation_id; "
            "generate a carousel first or use attach_media",
        }

    export_url = str(entry["export_url"])
    generation_id = str(entry["generation_id"])
    platform = str(entry.get("platform") or record.get("post_data", {}).get("platform") or "")

    from integrations.gamma_api import GammaAPIClient

    gamma = GammaAPIClient()

    pdf_path = await download_carousel_pdf_async(export_url, generation_id, DATA_DIR)
    if pdf_path:
        result = await asyncio.to_thread(
            _attach_media_entry,
            review_id,
            generation_id,
            {"pdf_path": pdf_path, "export_format": "pdf"},
        )
        if not result.get("success"):
            return result
        return {
            "success": True,
            "review_id": review_id,
            "generation_id": generation_id,
            "pdf_path": pdf_path,
            "platform": platform,
        }

    # Fallback: extract PNG card images. Reference only -- LinkedIn carousel
    # publish never attaches these as loose PNG media.
    try:
        image_paths = await gamma.download_card_images(
            export_url=export_url,
            dest_dir=str(DATA_DIR / "media"),
            generation_id=generation_id,
        )
    except Exception as e:
        return {"success": False, "error": f"Gamma export download failed: {e}"}
    if not image_paths:
        return {"success": False, "error": "Gamma export contained no card images"}

    result = await asyncio.to_thread(
        _attach_media_entry,
        review_id,
        generation_id,
        {"image_paths": image_paths},
    )
    if not result.get("success"):
        return result
    return {
        "success": True,
        "review_id": review_id,
        "generation_id": generation_id,
        "image_paths": image_paths,
        "platform": platform,
        "note": "PDF export unavailable; PNG zip archived as reference only",
    }


def _attach_media_entry(review_id: str, generation_id: str, updates: Dict) -> Dict:
    """Merge updates into the carousel media entry matching generation_id."""
    record = FEEDBACK_MANAGER._load_review_record(review_id)
    if record is None:
        return {"success": False, "error": f"Review '{review_id}' not found"}

    existing_media = record.get("media")
    if isinstance(existing_media, dict):
        merged = dict(existing_media)
    else:
        merged = {"carousels": [e for e in (existing_media or []) if isinstance(e, dict)]}

    carousels = []
    for entry in merged.get("carousels") or []:
        entry = dict(entry)
        if str(entry.get("generation_id") or "") == generation_id:
            entry.update(updates)
        carousels.append(entry)
    merged["carousels"] = carousels

    try:
        REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.ATTACH_MEDIA,
            media=merged,
        )
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}
    return {"success": True}


# ===================================================================
# SOURCE MATERIAL TOOLS
# ===================================================================


@mcp.tool()
def add_source_material(
    project_id: Optional[str] = None,
    title: str = "",
    url: Optional[str] = None,
    text_content: Optional[str] = None,
    note: Optional[str] = None,
    tags: Optional[List[str]] = None,
) -> Dict:
    """Add a source material to the Idea Lab.

    Source materials are inputs for idea generation — URLs, text excerpts,
    or notes. The type is auto-detected from what you provide.

    Args:
        project_id: Target project.
        title: Material title.
        url: URL to fetch content from.
        text_content: Text body to use as content.
        note: Additional notes.
        tags: Tags for categorization.
    """
    pid = _require_project(project_id, "editor", "add_source_material")
    result = IDEA_LAB.add_source_material(
        project_id=pid,
        title=title,
        url=url,
        text_content=text_content,
        note=note,
        tags=",".join(tags) if tags else None,
    )
    return _safe(result)


@mcp.tool()
def list_source_materials(
    project_id: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List source materials in the Idea Lab.

    Args:
        project_id: Target project.
        limit: Max items to return.
    """
    pid = _require_project(project_id, "viewer", "list_source_materials")
    records = IDEA_LAB.list_source_material(project_id=pid, limit=limit)
    return {"count": len(records), "items": [_safe(r) for r in records]}


@mcp.tool()
def get_source_material(material_id: str) -> Dict:
    """Get a source material by ID.

    Args:
        material_id: The material ID (sm_* format).
    """
    mat = _check_source_material_access(material_id, "viewer", "get_source_material")
    return _safe(mat)


@mcp.tool()
def enrich_source_material(material_id: str) -> Dict:
    """Enrich a source material — fetch URL content, extract key points, auto-tag.

    Args:
        material_id: The material to enrich.
    """
    _check_source_material_access(material_id, "editor", "enrich_source_material")
    return _safe(IDEA_LAB.enrich_source_material(material_id))


@mcp.tool()
def enrich_all_materials(project_id: Optional[str] = None) -> Dict:
    """Enrich all pending source materials for a project.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "editor", "enrich_all_materials")
    return _safe(IDEA_LAB.enrich_all_pending(pid))


@mcp.tool()
def delete_source_material(material_id: str) -> Dict:
    """Delete a source material.

    Args:
        material_id: The material to delete.
    """
    _check_source_material_access(material_id, "editor", "delete_source_material")
    ok = IDEA_LAB.delete_source_material(material_id)
    return {"success": ok, "deleted": material_id if ok else None}


# ===================================================================
# CONTENT IDEAS TOOLS
# ===================================================================


@mcp.tool()
def generate_ideas(
    project_id: Optional[str] = None,
    material_id: Optional[str] = None,
) -> Dict:
    """Generate content ideas from source materials.

    If material_id is given, generates ideas from that specific material.
    Otherwise generates ideas from all enriched materials in the project.

    Args:
        project_id: Target project.
        material_id: Optional specific source material to use.
    """
    pid = _require_project(project_id, "editor", "generate_ideas")

    if material_id:
        material = _check_source_material_access(material_id, "editor", "generate_ideas")
        if material.project_id != pid:
            raise AccessDeniedError("Source material does not belong to the requested project")
        return _safe(IDEA_LAB.generate_ideas_from_material(material_id, pid))
    return _safe(IDEA_LAB.generate_ideas_for_project(pid))


@mcp.tool()
def trigger_idea_mining(
    project_id: Optional[str] = None,
    max_ideas: int = 5,
    enqueue: bool = True,
) -> Dict:
    """Trigger Idea Lab mining for a project (draft ideas only).

    By default enqueues a ``mine_ideas`` worker job. Set enqueue=False to run
    synchronously via IdeaLab.mine_ideas. Ideas stay in draft until approved.

    Args:
        project_id: Target project (defaults to current).
        max_ideas: Cap on ideas to produce (1-20).
        enqueue: Queue a background job (True) or run sync (False).
    """
    pid = _require_project(project_id, "editor", "trigger_idea_mining")
    capped = max(1, min(int(max_ideas or 5), 20))
    if enqueue:
        job = JOB_QUEUE.enqueue(
            "mine_ideas",
            project_id=pid,
            payload={"project_id": pid, "max_ideas": capped},
        )
        return {
            "success": True,
            "mode": "queued",
            "job_id": job.get("job_id"),
            "project_id": pid,
            "max_ideas": capped,
        }
    ideas = IDEA_LAB.mine_ideas(project_id=pid, max_ideas=capped) or []
    idea_ids = [
        (i.get("idea_id") if isinstance(i, dict) else getattr(i, "idea_id", None)) for i in ideas
    ]
    idea_ids = [i for i in idea_ids if i]
    return {
        "success": True,
        "mode": "sync",
        "project_id": pid,
        "idea_ids": idea_ids,
        "count": len(idea_ids),
    }


@mcp.tool()
def mine_feedback_learning(
    project_id: Optional[str] = None,
    update_brand_voice: bool = False,
    enqueue: bool = True,
) -> Dict:
    """Mine review feedback_history into learning_patterns (self-learning).

    Separate from Idea Lab ``run_mining`` / ``trigger_idea_mining`` (materials →
    ideas). Scans approve / needs_work / decline feedback events, runs
    PatternExtractor, aggregates tag frequencies, and optionally merges an
    auto-marked section into brand_voice without wiping hand-written SoT.

    Default ``update_brand_voice=False`` for safety; pass True once ready
    to append/refresh the learned section.

    Args:
        project_id: Target project (defaults to current).
        update_brand_voice: Merge learned bans into brand_voice (default False).
        enqueue: Queue a background job (True) or run sync (False).
    """
    pid = _require_project(project_id, "editor", "mine_feedback_learning")
    payload = {
        "project_id": pid,
        "update_brand_voice": bool(update_brand_voice),
    }
    if enqueue:
        job = JOB_QUEUE.enqueue(
            "mine_feedback_learning",
            project_id=pid,
            payload=payload,
        )
        return {
            "success": True,
            "mode": "queued",
            "job_id": job.get("job_id"),
            "project_id": pid,
            "update_brand_voice": bool(update_brand_voice),
        }

    from learning.feedback_miner import FeedbackMiner

    miner = FeedbackMiner(
        store=STORE,
        project_manager=PROJECT_MANAGER,
        data_dir=str(DATA_DIR),
    )
    result = miner.mine(
        project_id=pid,
        update_brand_voice=bool(update_brand_voice),
    )
    result["mode"] = "sync"
    return result


@mcp.tool()
def add_content_idea(
    project_id: Optional[str] = None,
    title: str = "",
    hook: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    content_pillar: Optional[str] = None,
    suggested_format: Optional[str] = None,
    tags: Optional[List[str]] = None,
    rationale: Optional[str] = None,
    source_material_id: Optional[str] = None,
) -> Dict:
    """Manually add a content idea.

    Args:
        project_id: Target project.
        title: Idea title.
        hook: Hook or angle for the content.
        platforms: Target platforms (e.g. ['twitter', 'linkedin']).
        content_pillar: Content pillar (e.g. 'thought-leadership').
        suggested_format: Format hint (e.g. 'thread', 'carousel').
        tags: Categorization tags.
        rationale: Why this idea is worth pursuing.
        source_material_id: Optional linked source material.
    """
    pid = _require_project(project_id, "editor", "add_content_idea")
    result = IDEA_LAB.add_content_idea(
        project_id=pid,
        title=title,
        hook_angle=hook or "",
        target_platforms=platforms,
        content_pillar=content_pillar or "",
        rationale=rationale or "",
        suggested_format=suggested_format or "",
        source_material_ids=[source_material_id] if source_material_id else None,
        tags=",".join(tags) if tags else None,
    )
    return _safe(result)


@mcp.tool()
def list_content_ideas(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List content ideas in the Idea Lab.

    Args:
        project_id: Target project.
        status: Filter by status (draft, approved, rejected).
        limit: Max items to return.
    """
    pid = _require_project(project_id, "viewer", "list_content_ideas")
    records = IDEA_LAB.list_content_ideas(project_id=pid, status=status, limit=limit)
    return {"count": len(records), "items": [_safe(r) for r in records]}


@mcp.tool()
def get_content_idea(idea_id: str) -> Dict:
    """Get a content idea by ID.

    Args:
        idea_id: The idea ID (ci_* format).
    """
    idea = _check_content_idea_access(idea_id, "viewer", "get_content_idea")
    return _safe(idea)


@mcp.tool()
def evaluate_idea(
    idea_id: str,
    status: str,
    feedback: Optional[str] = None,
) -> Dict:
    """Evaluate a content idea — approve or reject it.

    Args:
        idea_id: The idea to evaluate.
        status: New status — 'approved' or 'rejected'.
        feedback: Optional evaluation feedback.
    """
    _check_content_idea_access(idea_id, "editor", "evaluate_idea")
    return _safe(IDEA_LAB.evaluate_content_idea(idea_id, status, feedback))


@mcp.tool()
def approve_and_generate_from_idea(
    idea_id: str,
    project_id: Optional[str] = None,
    target_platforms: Optional[List[str]] = None,
) -> Dict:
    """Approve an idea and auto-generate content from it.

    The idea is marked approved, then content is generated for each
    target platform and added to the review pipeline.

    Args:
        idea_id: The idea to approve and generate from.
        project_id: Target project.
        target_platforms: Platforms to generate for (default: idea's platforms).
    """
    pid = _require_project(project_id, "editor", "approve_and_generate_from_idea")
    idea = _check_content_idea_access(idea_id, "editor", "approve_and_generate_from_idea")
    if idea.project_id != pid:
        raise AccessDeniedError("Content idea does not belong to the requested project")
    # Sync bridge (no job row): pass FeedbackManager; optional platform override as list.
    result = IDEA_LAB.approve_and_generate_content(
        idea_id=idea_id,
        project_id=pid,
        feedback_manager=FEEDBACK_MANAGER,
        target_platforms=target_platforms,
    )
    return _safe(result)


@mcp.tool()
def delete_content_idea(idea_id: str) -> Dict:
    """Delete a content idea.

    Args:
        idea_id: The idea to delete.
    """
    _check_content_idea_access(idea_id, "editor", "delete_content_idea")
    ok = IDEA_LAB.delete_content_idea(idea_id)
    return {"success": ok, "deleted": idea_id if ok else None}


# ===================================================================
# MINING TOOLS
# ===================================================================


@mcp.tool()
def run_mining(project_id: Optional[str] = None) -> Dict:
    """Run the full mining pipeline: enrich all materials, then generate ideas.

    This is the one-shot 'make ideas from my materials' operation.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "editor", "run_mining")

    enrich_result = IDEA_LAB.enrich_all_pending(pid)
    ideas_result = IDEA_LAB.generate_ideas_for_project(pid)

    return {
        "success": True,
        "enrichment": {
            "enriched": enrich_result.get("enriched", 0),
            "skipped": enrich_result.get("skipped", 0),
            "errors": enrich_result.get("errors", 0),
        },
        "ideas": {
            "generated": ideas_result.get("generated", 0),
            "skipped": ideas_result.get("skipped", 0),
            "errors": ideas_result.get("errors", 0),
        },
    }


# ===================================================================
# PUBLISHING TOOLS
# ===================================================================


@mcp.tool()
def publish_content(
    review_id: str,
    platform: Optional[str] = None,
    scheduled_at: Optional[str] = None,
    use_next_slot: bool = False,
    publish_at: Optional[str] = None,
) -> Dict:
    """Publish content directly to a platform.

    Schedules the item to the configured provider (Typefully/Late/Nostr).
    If the record is still in ``pending_review``, this chains APPROVE then
    SCHEDULE so MCP clients can move freshly generated content from
    pending to scheduled in one call (the pre-migration one-shot
    behavior). If the record is already ``approved``, only SCHEDULE runs.
    Records in any other status (e.g. declined, scheduled) raise
    INVALID_TRANSITION.

    Args:
        review_id: The content to publish.
        platform: Override platform ('twitter', 'linkedin', 'nostr').
        scheduled_at: ISO datetime for scheduling. Publishes now if omitted.
        use_next_slot: Take Typefully's next free slot when no datetime is given.
        publish_at: Alias for scheduled_at.
    """
    _enforce_draft_only_no_schedule(
        publish=True,
        scheduled_at=scheduled_at,
        publish_at=publish_at,
        use_next_slot=use_next_slot,
    )
    record = _check_review_access(review_id, "publisher", "publish_content")
    scheduled_at = scheduled_at or publish_at

    fallback = platform or record.get("post_data", {}).get("platform", "twitter")

    try:
        if record.get("status") == "pending_review":
            REVIEW_WORKFLOW.transition(review_id, ReviewAction.APPROVE)
        scheduled = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.SCHEDULE,
            scheduled_date=scheduled_at,
            platform=fallback,
            use_next_slot=use_next_slot,
        )
    except ReviewTransitionError as e:
        return {
            "success": False,
            "error": e.message,
            "code": e.code,
            "provider": None,
        }

    return {
        "success": True,
        "provider": scheduled.raw.get("published_via"),
        "draft_id": scheduled.raw.get("draft_id"),
        "url": scheduled.raw.get("draft_url"),
        "error": None,
    }


@mcp.tool()
def list_scheduled_posts(
    project_id: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List scheduled/published posts.

    Args:
        project_id: Target project.
        limit: Max items to return.
    """
    pid = _require_project(project_id, "viewer", "list_scheduled_posts")
    records = STORE.list_scheduled_records(project_id=pid)[:limit]
    return {"count": len(records), "items": [_safe(r) for r in records]}


# ===================================================================
# REPLY TOOLS (replies as a growth lever)
# ===================================================================


@mcp.tool()
def create_reply_draft(
    project_id: Optional[str] = None,
    reply_to_url: str = "",
    content: str = "",
    reply_to_post_id: str = "",
    reply_target_author: str = "",
    platform: str = "twitter",
) -> Dict:
    """Create a reply draft (content_type=reply) in the review pipeline.

    The reply is checked against the project's reply guardrails (no links
    by default, brand bans, cross-brand mention block, near-duplicate
    detection vs recent replies). Violations are returned as clear coded
    errors and nothing is stored.

    Args:
        project_id: Target project.
        reply_to_url: URL of the post being replied to (required).
        content: The reply text (required).
        reply_to_post_id: Optional target post id.
        reply_target_author: Target author handle (used for per-author caps).
        platform: Publishing platform (default twitter/x).
    """
    pid = _require_project(project_id, "editor", "create_reply_draft")
    return REPLY_SERVICE.create_reply(
        pid,
        content,
        reply_to_url,
        reply_to_post_id=reply_to_post_id,
        reply_target_author=reply_target_author,
        platform=platform,
        channel="MCP",
    )


@mcp.tool()
def add_reply(
    project_id: Optional[str] = None,
    reply_to_url: str = "",
    content: str = "",
    reply_to_post_id: str = "",
    reply_target_author: str = "",
    platform: str = "twitter",
) -> Dict:
    """Alias of create_reply_draft (kept for short agent ergonomics)."""
    return create_reply_draft(
        project_id=project_id,
        reply_to_url=reply_to_url,
        content=content,
        reply_to_post_id=reply_to_post_id,
        reply_target_author=reply_target_author,
        platform=platform,
    )


@mcp.tool()
def list_replies(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List reply drafts in the review pipeline.

    Args:
        project_id: Target project.
        status: Optional status filter (pending_review, approved, scheduled,
                needs_work, declined, published).
        limit: Max items (default 20).
    """
    pid = _require_project(project_id, "viewer", "list_replies")
    return REPLY_SERVICE.list_replies(pid, status=status, limit=limit)


@mcp.tool()
def schedule_reply(
    review_id: str,
    scheduled_date: Optional[str] = None,
    feedback: str = "",
) -> Dict:
    """Approve and schedule a reply draft to the project's Typefully set.

    Enforces the project's pacing guardrails at the resolved time: daily
    cap (default 12), min spacing (default 20 min) with random 0-10 min
    jitter, and max 1 reply per target author per day. When
    ``scheduled_date`` is omitted the next compliant slot is computed.
    The reply publishes via Typefully v2 with the reply-to setting.

    Args:
        review_id: The reply draft to schedule.
        scheduled_date: Optional ISO datetime; auto-computed if omitted.
        feedback: Optional approval note.
    """
    _check_review_access(review_id, "publisher", "schedule_reply")
    return REPLY_SERVICE.schedule_reply(review_id, scheduled_date=scheduled_date, feedback=feedback)


@mcp.tool()
def sync_reply_metrics(project_id: Optional[str] = None) -> Dict:
    """Sync per-reply engagement metrics and mine top performers.

    Queues a ``sync_reply_metrics`` job: Typefully stats are stored per
    reply, published replies are marked, and replies crossing the
    project's ``top_performer_threshold`` are added to the Idea Lab as
    source material.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "publisher", "sync_reply_metrics")
    job = JOB_QUEUE.enqueue(
        "sync_reply_metrics",
        project_id=pid,
        payload={"project_id": pid},
    )
    return {"success": True, "queued": True, "job_id": job["job_id"]}


def _project_typefully_sets(pid: str) -> List[str]:
    from services.reply_metrics import social_set_ids_for_project

    return [str(s) for s in social_set_ids_for_project(PROJECT_MANAGER, pid)]


@mcp.tool()
def import_post_metrics(
    metrics: List[Dict[str, Any]],
    project_id: Optional[str] = None,
    source: str = "x_public_metrics",
) -> Dict:
    """Attach engagement numbers to this project's synced Typefully posts.

    Typefully's API has no analytics, so numbers come from X: pass one entry
    per post, identified by ``x_post_id`` / ``url`` (X status URL) or
    ``draft_id`` (Typefully id), with either ``public_metrics`` straight from
    the X API (impression_count, like_count, repost_count, reply_count,
    quote_count, bookmark_count) or ``metrics`` using local keys
    (impressions, likes, retweets, replies, quotes, bookmarks,
    profile_clicks, url_clicks). Run ``sync_analytics`` first so the posts
    exist. Only posts in the project's social sets are updated; metrics are
    preserved across later Typefully re-syncs.

    Args:
        metrics: List of per-post metric entries (max 500).
        project_id: Target project.
        source: Label stored with the numbers (default ``x_public_metrics``).
    """
    from analytics.typefully_analytics import TypefullyAnalytics

    pid = _require_project(project_id, "publisher", "import_post_metrics")
    if not isinstance(metrics, list):
        raise ValueError("metrics must be a list of entries")
    if len(metrics) > 500:
        raise ValueError("at most 500 entries per call")
    sets = _project_typefully_sets(pid)
    if not sets:
        return {"success": False, "error": "project has no Typefully social set configured"}
    analytics = TypefullyAnalytics.offline(data_dir=str(DATA_DIR))
    result = analytics.import_post_metrics(metrics, source=source, social_set_ids=sets)
    return {"success": True, "project_id": pid, **result}


@mcp.tool()
def get_post_metrics(
    project_id: Optional[str] = None,
    limit: int = 50,
    only_with_metrics: bool = False,
) -> Dict:
    """List this project's published posts with their latest engagement numbers.

    Newest first. Each post has its Typefully draft id, X/LinkedIn URL,
    published_at, metrics (impressions, likes, retweets, replies, quotes,
    bookmarks), engagement rate, and when/where the numbers came from.

    Args:
        project_id: Target project.
        limit: Max posts (1-200).
        only_with_metrics: Skip posts that have no numbers yet.
    """
    from analytics.typefully_analytics import TypefullyAnalytics

    pid = _require_project(project_id, "viewer", "get_post_metrics")
    sets = _project_typefully_sets(pid)
    if not sets:
        return {"project_id": pid, "count": 0, "posts": []}
    analytics = TypefullyAnalytics.offline(data_dir=str(DATA_DIR))
    posts = analytics.list_post_metrics(
        social_set_ids=sets,
        limit=max(1, min(int(limit), 200)),
        only_with_metrics=only_with_metrics,
    )
    keep = (
        "draft_id", "status", "platform", "published_at", "x_published_url",
        "linkedin_published_url", "content", "metrics", "calculated_metrics",
        "metrics_source", "metrics_collected_at", "social_set_id",
    )
    return {
        "project_id": pid,
        "count": len(posts),
        "posts": [{k: p.get(k) for k in keep} for p in posts],
    }


@mcp.tool()
def find_reply_targets(
    project_id: Optional[str] = None,
    max_results: int = 25,
    query: Optional[str] = None,
) -> Dict:
    """Find scored X reply targets (mentions + recent search).

    Requires BOTH ``DRAPER_X_SEARCH_ENABLED`` (env) and the project
    setting ``x_search_enabled``; both default to OFF. When disabled, no
    HTTP calls are made and a clear "disabled" message is returned.
    Scoring: mentions first, posts <2h old, authors 1k-200k followers,
    project topic keywords, open threads.

    Args:
        project_id: Target project.
        max_results: Max candidates per source (10-100, default 25).
        query: Optional raw X v2 search query override.
    """
    pid = _require_project(project_id, "editor", "find_reply_targets")
    return REPLY_TARGETING.find_targets(
        pid, max_results=max(10, min(max_results, 100)), query=query
    )


@mcp.tool()
def import_reply_targets(
    project_id: Optional[str] = None,
    source: Optional[List[List[str]]] = None,
    path: Optional[str] = None,
) -> Dict:
    """Import a reply-target list produced by an external research run.

    Accepts either an inline ``source`` list (``[[url, suggested_reply],
    ...]`` or ``[{"url": ..., "reply": ...}, ...]``) or a ``path`` to a
    JSON file with the same shape. Imports are per project, idempotent on
    target URL, and stored as reply targets for create_reply_draft.

    Args:
        project_id: Target project.
        source: Inline target list.
        path: Path to a JSON file with the target list.
    """
    pid = _require_project(project_id, "editor", "import_reply_targets")
    if source is None and not path:
        return {"success": False, "error": "Provide source (inline list) or path"}
    label = "import"
    if path:
        import os.path

        label = f"import:{os.path.basename(path)}"
    return _safe(
        _import_reply_targets(
            STORE, pid, source if source is not None else path, source_label=label
        )
    )


@mcp.tool()
def import_feedback_log(
    project_id: Optional[str] = None,
    path: Optional[str] = None,
    entries: Optional[List[Dict]] = None,
) -> Dict:
    """Import a reply feedback log as reply records.

    Entries carry a reply target URL plus an action (approved / edited /
    killed), a reason, and optionally the original draft (edit diffs are
    stored). Each becomes a reply review record whose feedback history is
    tagged ``kind=reply``, so ``mine_feedback_learning`` includes replies.

    Args:
        project_id: Target project.
        path: Path to a JSON (or JSONL) feedback log.
        entries: Inline log entries.
    """
    pid = _require_project(project_id, "editor", "import_feedback_log")
    if not path and entries is None:
        return {"success": False, "error": "Provide path or entries"}
    return _safe(
        _import_feedback_log(FEEDBACK_MANAGER, STORE, pid, entries if entries is not None else path)
    )


@mcp.tool()
def get_approval_digest(
    project_id: Optional[str] = None,
    post: bool = False,
) -> Dict:
    """Get the approval digest: pending replies and posts per project.

    Returns every project's pending replies/posts (or one project's when
    ``project_id`` is given). With ``post=True`` the digest is also sent
    to the webhook configured via ``DRAPER_DIGEST_WEBHOOK_URL`` (Slack or
    Telegram); posting is OFF unless that env var is set.

    Args:
        project_id: Restrict to one project (all projects if omitted).
        post: Also post to DRAPER_DIGEST_WEBHOOK_URL when set.
    """
    principal = _current_mcp_principal()
    if project_id:
        pid = _require_project(project_id, "viewer", "get_approval_digest")
        project_ids = [pid]
    elif principal.is_admin:
        project_ids = None
    else:
        project_ids = list(principal.project_ids)
        if not project_ids:
            return {"projects": [], "totals": {"replies": 0, "posts": 0}}

    digest = DIGEST_SERVICE.build_digest(project_ids=project_ids)
    if post:
        digest["webhook"] = DIGEST_SERVICE.post_to_webhook(digest)
    return digest


@mcp.tool()
def create_quote_draft(
    project_id: Optional[str] = None,
    content: str = "",
    quote_post_url: str = "",
    quote_angle: str = "",
    platform: str = "twitter",
    rotate_if_blocked: bool = False,
) -> Dict:
    """Create a quote-post draft (content_type=quote) in the review pipeline.

    Runs PrePublishGate and Truth-Lint in quote mode. Angle tags rotate
    under per-project cooldowns so the same quote angle is not reused
    back-to-back.
    """
    pid = _require_project(project_id, "editor", "create_quote_draft")
    return QUOTE_SERVICE.create_quote(
        pid,
        content,
        quote_post_url,
        quote_angle=quote_angle,
        platform=platform,
        channel="MCP",
        rotate_if_blocked=rotate_if_blocked,
    )


@mcp.tool()
def list_quotes(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List quote-post drafts in the review pipeline."""
    pid = _require_project(project_id, "viewer", "list_quotes")
    return QUOTE_SERVICE.list_quotes(pid, status=status, limit=limit)


@mcp.tool()
def list_handoff_queue(
    project_id: Optional[str] = None,
    status: Optional[str] = "ready",
) -> Dict:
    """List human-handoff reply cards (ready items by default).

    Stale cards past their best-before TTL are expired automatically.
    """
    pid = _require_project(project_id, "viewer", "list_handoff_queue")
    return HANDOFF_SERVICE.list_queue(pid, status=status)


@mcp.tool()
def mark_handoff(
    handoff_id: str,
    status: str = "handed_off",
) -> Dict:
    """Mark a handoff card as handed_off, posted, or expired."""
    _assert_mcp_tool_allowed("mark_handoff")
    record = HANDOFF_SERVICE.get(handoff_id)
    if not record:
        return {"success": False, "error": f"Handoff not found: {handoff_id}"}
    project_id = record.get("project_id")
    if not project_id:
        return {"success": False, "error": "Handoff record is missing project_id"}
    _require_project(project_id, "publisher", "mark_handoff")
    result = HANDOFF_SERVICE.mark(handoff_id, status)
    from services.audit_log import record_audit_event

    record_audit_event(
        STORE,
        action="mark_handoff",
        project_id=project_id,
        review_id=record.get("review_id"),
        metadata={"handoff_id": handoff_id, "status": status},
    )
    return result


@mcp.tool()
def unquarantine_content(
    review_id: str,
    feedback: str = "",
) -> Dict:
    """Move a quarantined draft back to pending_review.

    Quarantined items cannot be approved, scheduled, or published until
    this explicit unquarantine action runs. Ideas-only tokens cannot call
    this tool.
    """
    record = _check_review_access(review_id, "editor", "unquarantine_content")
    if str(record.get("status") or "") != "quarantined" and not record.get("quarantined"):
        return {
            "success": False,
            "error": f"{review_id} is not quarantined",
            "status": record.get("status"),
        }
    try:
        updated = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.UNQUARANTINE,
            feedback=feedback or "Unquarantined for review",
        )
    except ReviewTransitionError as exc:
        return {"success": False, "error": exc.message, "code": exc.code}
    return {
        "success": True,
        "review_id": review_id,
        "status": updated.raw.get("status"),
    }


@mcp.tool()
def unstick_scheduled(
    project_id: Optional[str] = None,
    dry_run: bool = True,
) -> Dict:
    """Admin: reconcile reviews stuck in 'scheduled' (dry-run by default).

    Items stuck in ``scheduled`` that never reached Typefully fail every
    later action with INVALID_TRANSITION. This tool checks each stuck item
    against the provider draft state and plans: mark ``published`` (draft
    published), leave ``scheduled`` (draft exists), or reset to
    ``pending_review`` (no draft). Pass ``dry_run=False`` to apply.

    Args:
        project_id: Restrict to one project (all projects if omitted).
        dry_run: Plan only (default) or apply (False).
    """
    _require_mcp_admin("unstick_scheduled")
    return SCHEDULED_RECONCILER.reconcile(project_id=project_id, dry_run=dry_run)


# ===================================================================
# POSTIZ TOOLS (second publisher, OFF by default)
# ===================================================================


@mcp.tool()
def postiz_status(project_id: Optional[str] = None) -> Dict:
    """Postiz publisher status: flags, URL/key presence, and connectivity.

    Shows the global flag (DRAPER_POSTIZ_ENABLED), the per-project flag
    (postiz_enabled), whether a Postiz URL and API key are configured
    (yes/no -- the key itself is NEVER returned), and the is-connected
    ping. The ping is read-only and allowed even when Postiz is disabled.

    Args:
        project_id: Target project (defaults to the current selection).
    """
    pid = _require_project(project_id, "viewer", "postiz_status")
    return _safe(POSTIZ_SERVICE.status(pid))


@mcp.tool()
def postiz_list_channels(project_id: Optional[str] = None) -> Dict:
    """List Postiz integrations plus this project's channel mapping.

    Read-only and allowed even when Postiz is disabled (it still needs a
    configured URL/key to reach the instance). Shows each integration's
    id, provider identifier, name, and which Draper platforms already map
    to it.

    Args:
        project_id: Target project (defaults to the current selection).
    """
    pid = _require_project(project_id, "viewer", "postiz_list_channels")
    return _safe(POSTIZ_SERVICE.list_channels(pid))


@mcp.tool()
def postiz_set_channel_mapping(
    project_id: Optional[str] = None,
    platform: str = "",
    integration_id: str = "",
    settings: Optional[Dict] = None,
    identifier: str = "",
    enabled: bool = True,
    clear: bool = False,
) -> Dict:
    """Set or clear a per-project Postiz channel mapping.

    Maps a Draper platform (reddit, instagram, facebook, youtube, tiktok,
    pinterest, telegram, discord, gmb, threads, bluesky, mastodon, ...) to
    a Postiz integration id. ``settings`` are the default provider
    settings merged into every post (e.g. reddit subreddit/title,
    pinterest board, discord channel). Refuses: disabled Postiz, isolated
    projects without their own instance, and integrations already mapped
    by another project (cross-brand channel reuse).

    Args:
        project_id: Target project.
        platform: Draper platform name (lowercase).
        integration_id: Postiz integration id (required unless clear=True).
        settings: Optional default provider settings for this channel.
        identifier: Optional Postiz provider identifier (auto-detected when
            the instance is reachable).
        enabled: Enable/disable just this channel mapping.
        clear: Remove the mapping for the platform instead of setting it.
    """
    pid = _require_project(project_id, "editor", "postiz_set_channel_mapping")
    return _safe(
        POSTIZ_SERVICE.set_channel_mapping(
            pid,
            platform,
            integration_id=integration_id or None,
            settings=settings,
            identifier=identifier,
            enabled=enabled,
            clear=clear,
        )
    )


@mcp.tool()
def postiz_set_enabled(
    project_id: Optional[str] = None,
    enabled: bool = False,
    dedicated_instance: Optional[bool] = None,
) -> Dict:
    """Toggle the per-project ``postiz_enabled`` setting.

    This is one of TWO required switches: the global env flag
    ``DRAPER_POSTIZ_ENABLED`` must ALSO be on for any Postiz publish.
    Publishing additionally requires a configured URL/key and channel
    mappings. Projects flagged ``postiz_dedicated_instance`` must point at
    their own instance first.

    Args:
        project_id: Target project (defaults to the current selection).
        enabled: True to enable, False (default) to disable.
        dedicated_instance: Optional. True forbids the shared Postiz instance
            for this project (it then needs its own URL + key); False lifts
            the restriction; omit to leave it unchanged.
    """
    pid = _require_project(project_id, "editor", "postiz_set_enabled")
    settings = PROJECT_MANAGER.get_project_settings(pid) or {}
    settings["postiz_enabled"] = bool(enabled)
    if dedicated_instance is not None:
        settings["postiz_dedicated_instance"] = bool(dedicated_instance)
    PROJECT_MANAGER.save_project_settings(pid, settings)
    return {
        "success": True,
        "project_id": pid,
        "postiz_enabled": bool(enabled),
        "postiz_dedicated_instance": bool(settings.get("postiz_dedicated_instance", False)),
        "note": (
            "Postiz also requires DRAPER_POSTIZ_ENABLED=1 (env) before it "
            "will publish."
        ),
    }


@mcp.tool()
def postiz_schedule(
    project_id: Optional[str] = None,
    review_id: str = "",
    content: str = "",
    platform: str = "",
    scheduled_date: Optional[str] = None,
    follow_up_items: Optional[List[str]] = None,
    provider_settings: Optional[Dict] = None,
    as_draft: bool = False,
    auto_publish: bool = False,
    dry_run: bool = True,
) -> Dict:
    """Schedule content to Postiz (dry run by default).

    Two modes:
    1. ``review_id`` -- schedule an APPROVED review item on a mapped
       platform. Uses the review workflow (status becomes scheduled, the
       Postiz post id is stored on the record).
    2. ``content`` -- schedule supplied text directly on a mapped platform.

    ``dry_run=True`` (default) returns the EXACT JSON payload that would
    be sent to POST /posts without calling the API. Every path goes
    through the guardrails (brand bans, cross-brand mentions, reply
    pacing) and the dedicated-instance/cross-brand isolation checks. Third-party
    replies are refused: Postiz cannot reply to external posts; use
    ``follow_up_items`` for comments on our OWN posts.

    Args:
        project_id: Target project (used with ``content``).
        review_id: Approved review item to schedule.
        content: Raw text to publish (used when review_id is empty).
        platform: Draper platform (defaults to the record's platform).
        scheduled_date: ISO datetime; omit for a draft.
        follow_up_items: Extra thread/comment items on our own post.
        provider_settings: Per-request overrides over the mapping defaults
            (e.g. subreddit/title for reddit).
        as_draft: Create as Postiz draft (ignored when scheduled_date set).
        auto_publish: Explicitly request type "now" (rare; rate-limited).
        dry_run: Return the payload without POSTing (default True).
    """
    if review_id:
        return _postiz_schedule_review(
            review_id,
            platform=platform,
            scheduled_date=scheduled_date,
            follow_up_items=follow_up_items,
            provider_settings=provider_settings,
            as_draft=as_draft,
            auto_publish=auto_publish,
            dry_run=dry_run,
        )
    if not (content or "").strip():
        return {"success": False, "error": "Provide review_id or content"}
    pid = _require_project(project_id, "publisher", "postiz_schedule")
    if not platform:
        return {"success": False, "error": "platform is required with content"}
    try:
        scheduled_at = (
            datetime.fromisoformat(scheduled_date.replace("Z", "+00:00"))
            if scheduled_date
            else None
        )
    except ValueError:
        return {"success": False, "error": f"Invalid scheduled_date: {scheduled_date}"}
    try:
        built = POSTIZ_SERVICE.build_schedule_payload(
            pid,
            platform,
            content=content,
            scheduled_at=scheduled_at,
            follow_up_items=follow_up_items,
            provider_settings=provider_settings,
            as_draft=as_draft,
            auto_publish=auto_publish,
        )
    except PostizPublishError as exc:
        return exc.to_dict()
    if dry_run:
        return {"success": True, "dry_run": True, **built}
    result = POSTIZ_SERVICE.publish_text(
        pid,
        platform,
        content,
        scheduled_at=scheduled_at,
        follow_up_items=follow_up_items,
        provider_settings=provider_settings,
        as_draft=as_draft,
        auto_publish=auto_publish,
    )
    return _safe(result)


def _postiz_schedule_review(
    review_id: str,
    *,
    platform: str,
    scheduled_date: Optional[str],
    follow_up_items: Optional[List[str]],
    provider_settings: Optional[Dict],
    as_draft: bool,
    auto_publish: bool,
    dry_run: bool,
) -> Dict:
    """Schedule (or dry-run) an approved review record via Postiz."""
    record = _check_review_access(review_id, "publisher", "postiz_schedule")
    post_data = record.get("post_data") or {}
    resolved_platform = platform or post_data.get("platform", "")
    if not resolved_platform:
        return {"success": False, "error": "No platform on the record; pass platform"}
    if post_data.get("reply_to_url") or post_data.get("reply_to_post_id"):
        # Ownership (own Postiz post vs third-party) is checked by the
        # publish gate; refuse third-party targets here without HTTP.
        if not _reply_targets_own_postiz_post(record):
            return {
                "success": False,
                "code": "unsupported",
                "error": (
                    "Postiz cannot reply to third-party posts; only follow-up "
                    "comments on our own Postiz posts (extra thread items) "
                    "are supported"
                ),
            }
    if record.get("status") != "approved" and not dry_run:
        return {
            "success": False,
            "error": (
                f"Review {review_id} is '{record.get('status')}' -- only "
                "approved items can be scheduled (dry_run=True works from "
                "any status)"
            ),
            "code": "INVALID_TRANSITION",
        }
    try:
        scheduled_at = (
            datetime.fromisoformat(scheduled_date.replace("Z", "+00:00"))
            if scheduled_date
            else None
        )
    except ValueError:
        return {"success": False, "error": f"Invalid scheduled_date: {scheduled_date}"}

    record_project_id = record.get("project_id") or post_data.get("project_id")
    try:
        built = POSTIZ_SERVICE.build_schedule_payload(
            record_project_id,
            resolved_platform,
            content=post_data.get("content", ""),
            scheduled_at=scheduled_at,
            follow_up_items=follow_up_items,
            provider_settings=provider_settings,
            as_draft=as_draft,
            auto_publish=auto_publish,
            is_reply=post_data.get("content_type") == "reply",
            reply_target_author=post_data.get("reply_target_author", ""),
            has_third_party_reply_target=False,
            exclude_review_id=review_id,
        )
    except PostizPublishError as exc:
        return exc.to_dict()
    if dry_run:
        return {"success": True, "dry_run": True, **built}

    try:
        scheduled = REVIEW_WORKFLOW.transition(
            review_id,
            ReviewAction.SCHEDULE,
            feedback="Scheduled via Postiz",
            scheduled_date=scheduled_date,
            provider_name="postiz",
            platform=resolved_platform,
            use_next_slot=not bool(scheduled_date),
        )
    except ReviewTransitionError as e:
        return {"success": False, "error": e.message, "code": e.code}
    raw = scheduled.raw
    return {
        "success": True,
        "review_id": review_id,
        "provider": raw.get("published_via"),
        "post_id": raw.get("draft_id"),
        "url": raw.get("draft_url"),
        "status": raw.get("status"),
    }


def _reply_targets_own_postiz_post(record: Dict) -> bool:
    """True when the record's reply_to_post_id is one of our Postiz posts."""
    post_data = record.get("post_data") or {}
    target_id = str(post_data.get("reply_to_post_id") or "")
    if not target_id:
        return False
    project_id = record.get("project_id") or post_data.get("project_id")
    for candidate in STORE.list_review_records(project_id=project_id) or []:
        if (
            str(candidate.get("published_via") or "").lower() == "postiz"
            and str(candidate.get("draft_id") or "") == target_id
        ):
            return True
    return False


@mcp.tool()
def postiz_sync_metrics(project_id: Optional[str] = None) -> Dict:
    """Run the Postiz status reconcile + analytics sync for a project.

    Reconciles Postiz-scheduled records against provider truth (QUEUE
    stays scheduled, PUBLISHED becomes published with the releaseURL as
    post URL, ERROR surfaces the provider error) and stores per-post
    analytics (likes, comments, shares, impressions/views) into the same
    metrics fields the learning/feedback loop reads.

    Args:
        project_id: Target project (defaults to the current selection).
    """
    pid = _require_project(project_id, "publisher", "postiz_sync_metrics")
    return _safe(POSTIZ_SERVICE.sync_metrics(pid))


# ===================================================================
# ANALYTICS TOOLS
# ===================================================================


@mcp.tool()
def get_analytics(project_id: Optional[str] = None) -> Dict:
    """Get analytics overview for a project.

    Returns content counts by status, platform breakdown, and
    recent performance data.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "viewer", "get_analytics")
    reviews = FEEDBACK_MANAGER._load_reviews()
    stats = FEEDBACK_MANAGER.get_stats()

    platform_breakdown = {}
    status_counts = {
        "pending_review": 0,
        "approved": 0,
        "scheduled": 0,
        "needs_work": 0,
        "declined": 0,
    }

    project_items = 0
    for rid, rec in reviews.items():
        rec_pid = rec.get("project_id") or rec.get("post_data", {}).get("project_id")
        if rec_pid and rec_pid != pid:
            continue
        project_items += 1
        st = rec.get("status", "pending_review")
        status_counts[st] = status_counts.get(st, 0) + 1
        plat = rec.get("post_data", {}).get("platform", "unknown")
        if plat not in platform_breakdown:
            platform_breakdown[plat] = 0
        platform_breakdown[plat] += 1

    result = {
        "project_id": pid,
        "total_content": project_items,
        "by_status": status_counts,
        "by_platform": platform_breakdown,
    }
    if _current_mcp_principal().is_admin:
        result["global_stats"] = stats
    return result


@mcp.tool()
def sync_analytics(project_id: Optional[str] = None) -> Dict:
    """Sync analytics data from Typefully and other providers.

    Triggers a background sync of engagement metrics.
    """
    pid = _require_project(project_id, "publisher", "sync_analytics")
    job = JOB_QUEUE.enqueue(
        "sync_analytics",
        project_id=pid,
        payload={"project_id": pid},
    )
    return {"success": True, "queued": True, "job_id": job["job_id"]}


# ===================================================================
# JOB QUEUE TOOLS
# ===================================================================


@mcp.tool()
def list_jobs(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> Dict:
    """List background jobs.

    Args:
        status: Filter by status (pending, running, completed, failed, cancelled).
        limit: Max items to return.
    """
    principal = _current_mcp_principal()
    if project_id:
        _check_mcp_project(project_id, "viewer", "list_jobs")
        records = STORE.list_job_records(project_id=project_id, status=status, limit=limit)
    elif principal.is_admin:
        records = STORE.list_job_records(status=status, limit=limit)
    elif len(principal.project_ids) == 1:
        pid = principal.project_ids[0]
        _check_mcp_project(pid, "viewer", "list_jobs")
        records = STORE.list_job_records(project_id=pid, status=status, limit=limit)
    else:
        raise AccessDeniedError("Pass project_id when this token has multiple project roles")
    return {"count": len(records), "items": [_safe(r) for r in records]}


@mcp.tool()
def get_job_status(job_id: str) -> Dict:
    """Get the status of a background job.

    Args:
        job_id: The job ID to check.
    """
    record = _check_job_access(job_id, "viewer", "get_job_status")
    return _safe(record)


@mcp.tool()
def cancel_job(job_id: str) -> Dict:
    """Cancel a pending or running job.

    Args:
        job_id: The job to cancel.
    """
    _check_job_access(job_id, "publisher", "cancel_job")
    record = STORE.cancel_job(job_id)
    if not record:
        raise ValueError(f"Cannot cancel job: {job_id}")
    return {"success": True, "job_id": job_id}


# ===================================================================
# PROJECT CONFIGURATION TOOLS
# ===================================================================


@mcp.tool()
def get_content_plan(project_id: Optional[str] = None) -> Dict:
    """Get the content plan for a project.

    Returns the markdown content plan with weekly themes, pillars,
    and content types.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "viewer", "get_content_plan")
    content = PROJECT_MANAGER.get_content_plan(pid)
    return {"project_id": pid, "content_plan": content or None}


@mcp.tool()
def update_content_plan(
    project_id: Optional[str] = None,
    content: str = "",
) -> Dict:
    """Update the content plan for a project.

    Args:
        project_id: Target project.
        content: Full markdown content plan.
    """
    pid = _require_project(project_id, "editor", "update_content_plan")
    PROJECT_MANAGER.save_content_plan(pid, content)
    plan_path = DATA_DIR / "projects" / pid / "content_plan.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(content)
    return {"success": True, "project_id": pid}


@mcp.tool()
def get_brand_voice(project_id: Optional[str] = None) -> Dict:
    """Get the brand voice guidelines for a project.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "viewer", "get_brand_voice")
    voice_path = DATA_DIR / "projects" / pid / "brand_voice.md"
    if voice_path.exists():
        return {"project_id": pid, "brand_voice": voice_path.read_text()}
    return {"project_id": pid, "brand_voice": None}


@mcp.tool()
def update_brand_voice(
    project_id: Optional[str] = None,
    content: str = "",
) -> Dict:
    """Update the brand voice guidelines.

    Args:
        project_id: Target project.
        content: Brand voice markdown content.
    """
    pid = _require_project(project_id, "editor", "update_brand_voice")
    voice_path = DATA_DIR / "projects" / pid / "brand_voice.md"
    voice_path.parent.mkdir(parents=True, exist_ok=True)
    voice_path.write_text(content)
    return {"success": True, "project_id": pid}


@mcp.tool()
def get_project_settings(project_id: Optional[str] = None) -> Dict:
    """Get project settings including integrations and posting strategy.

    Args:
        project_id: Target project.
    """
    pid = _require_project(project_id, "viewer", "get_project_settings")
    settings = PROJECT_MANAGER.get_project_settings(pid)
    return {"project_id": pid, "settings": settings}


@mcp.tool()
def get_truth_locks(project_id: Optional[str] = None) -> Dict:
    """Read per-project truth locks (approved facts, banned claims, redaction)."""
    pid = _require_project(project_id, "viewer", "get_truth_locks")
    from services.truth_locks import TruthLockStore

    return {"project_id": pid, "truth_locks": TruthLockStore(STORE).get(pid)}


@mcp.tool()
def update_truth_locks(
    project_id: Optional[str] = None,
    locks: Optional[Dict] = None,
) -> Dict:
    """Replace or merge per-project truth locks."""
    pid = _require_project(project_id, "editor", "update_truth_locks")
    from services.truth_locks import TruthLockStore

    saved = TruthLockStore(STORE).update(pid, locks or {})
    from services.audit_log import record_audit_event

    record_audit_event(
        STORE,
        action="truth_locks_update",
        project_id=pid,
        metadata={"keys": sorted((locks or {}).keys())},
    )
    return {"success": True, "project_id": pid, "truth_locks": saved}


@mcp.tool()
def import_truth_locks(
    project_id: Optional[str] = None,
    payload: Optional[Dict] = None,
) -> Dict:
    """Import truth locks from an inline JSON object.

    Filesystem paths are intentionally rejected so MCP callers cannot read
    arbitrary server files. Use the CLI/internal loader for local files.
    """
    pid = _require_project(project_id, "editor", "import_truth_locks")
    from services.truth_locks import TruthLockStore

    if not isinstance(payload, dict) or not payload:
        return {"success": False, "error": "Provide an inline payload object"}
    saved = TruthLockStore(STORE).import_payload(pid, payload)
    return {"success": True, "project_id": pid, "truth_locks": saved}


@mcp.tool()
def run_truth_lint(
    review_id: str = "",
    content: str = "",
    project_id: Optional[str] = None,
    mode: str = "",
) -> Dict:
    """Run deterministic Truth-Lint on a review or raw copy."""
    from services.truth_lint import TruthLintEngine

    engine = TruthLintEngine(store=STORE)
    if review_id:
        record = _check_review_access(review_id, "viewer", "run_truth_lint")
        result = engine.evaluate_record(record, mode=mode)
        return {"review_id": review_id, **result.to_dict()}
    pid = _require_project(project_id, "viewer", "run_truth_lint")
    result = engine.evaluate(content, project_id=pid, mode=mode)
    return {"project_id": pid, **result.to_dict()}


@mcp.tool()
def get_platform_constraints(project_id: Optional[str] = None) -> Dict:
    """Read per-project platform constraints."""
    pid = _require_project(project_id, "viewer", "get_platform_constraints")
    from services.platform_constraints import load_platform_constraints

    return {"project_id": pid, "platform_constraints": load_platform_constraints(STORE, pid)}


@mcp.tool()
def update_platform_constraints(
    project_id: Optional[str] = None,
    constraints: Optional[Dict] = None,
) -> Dict:
    """Update per-project platform constraints."""
    pid = _require_project(project_id, "editor", "update_platform_constraints")
    from services.platform_constraints import save_platform_constraints

    saved = save_platform_constraints(STORE, pid, constraints or {})
    return {"success": True, "project_id": pid, "platform_constraints": saved}


# ===================================================================
# PHASE 3: ATTRIBUTION, CO-WRITE, GSC, AUDIT
# ===================================================================


@mcp.tool()
def import_plausible_metrics(
    payload: Optional[Dict[str, Any]] = None,
    project_id: Optional[str] = None,
) -> Dict:
    """Import a Plausible metrics snapshot from inline JSON (no filesystem paths)."""
    pid = _require_project(project_id, "publisher", "import_plausible_metrics")
    from analytics.funnel_attribution import FunnelAttributionStore

    if payload is None:
        return {"success": False, "error": "Provide an inline payload object"}
    try:
        return FunnelAttributionStore(STORE).import_plausible(pid, payload)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def sync_plausible_metrics(
    project_id: Optional[str] = None,
    period: str = "7d",
) -> Dict:
    """Fetch Plausible stats through the SSRF-safe HTTP client and store them.

    Site id, API key, and base URL are resolved from server env / per-project
    config. Caller-supplied hosts or secrets are not accepted.
    """
    pid = _require_project(project_id, "publisher", "sync_plausible_metrics")
    from analytics.funnel_attribution import FunnelAttributionStore, PlausibleClient

    try:
        client = PlausibleClient(project_manager=PROJECT_MANAGER, project_id=pid)
        return FunnelAttributionStore(STORE).sync_plausible(pid, client=client, period=period)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def import_gsc_metrics(
    payload: Any = None,
    project_id: Optional[str] = None,
) -> Dict:
    """Import Google Search Console metrics from inline JSON."""
    pid = _require_project(project_id, "publisher", "import_gsc_metrics")
    from analytics.funnel_attribution import FunnelAttributionStore

    if payload is None:
        return {"success": False, "error": "Provide an inline payload"}
    try:
        return FunnelAttributionStore(STORE).import_gsc_metrics(pid, payload)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def import_funnel_events(
    payload: Any = None,
    project_id: Optional[str] = None,
) -> Dict:
    """Import conversion / funnel events tied to review_id, pillar, or UTM campaign."""
    pid = _require_project(project_id, "publisher", "import_funnel_events")
    from analytics.funnel_attribution import FunnelAttributionStore

    if payload is None:
        return {"success": False, "error": "Provide an inline payload"}
    try:
        return FunnelAttributionStore(STORE).import_conversions(pid, payload)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def import_linkedin_metrics(
    metrics: Any = None,
    csv_text: Optional[str] = None,
    project_id: Optional[str] = None,
) -> Dict:
    """Import LinkedIn impressions/clicks/engagements from inline JSON or CSV text.

    Filesystem paths are rejected. Pass ``metrics`` as a list/object or
    ``csv_text`` as the CSV body.
    """
    pid = _require_project(project_id, "publisher", "import_linkedin_metrics")
    from analytics.linkedin_metrics import import_linkedin_metrics as _import

    try:
        return _import(
            STORE,
            pid,
            metrics=metrics,
            csv_text=csv_text,
            data_dir=str(DATA_DIR),
            social_set_ids=_project_typefully_sets(pid),
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def get_funnel_attribution(project_id: Optional[str] = None) -> Dict:
    """Return the latest funnel attribution summary for a project."""
    pid = _require_project(project_id, "viewer", "get_funnel_attribution")
    from analytics.funnel_attribution import FunnelAttributionStore

    return FunnelAttributionStore(STORE).funnel_summary(pid)


@mcp.tool()
def get_funnel_rankings(project_id: Optional[str] = None) -> Dict:
    """Return funnel-aware pillar/hook rankings for a project (read-only)."""
    pid = _require_project(project_id, "viewer", "get_funnel_rankings")
    from analytics.analytics_optimizer import AnalyticsOptimizer

    optimizer = AnalyticsOptimizer(
        {},
        {},
        data_dir=str(DATA_DIR),
        store=STORE,
        project_id=pid,
    )
    recs = optimizer.generate_content_recommendations()
    return {
        "project_id": pid,
        "ranking_basis": recs.get("ranking_basis"),
        "pillars_to_increase": recs.get("pillars_to_increase") or [],
        "pillars_to_decrease": recs.get("pillars_to_decrease") or [],
        "hooks_to_use": recs.get("hooks_to_use") or [],
        "funnel": recs.get("funnel") or {},
    }


@mcp.tool()
def import_gsc_opportunities(
    payload: Any = None,
    project_id: Optional[str] = None,
) -> Dict:
    """Ingest GSC striking-distance and low-CTR opportunities into Idea Lab."""
    pid = _require_project(project_id, "editor", "import_gsc_opportunities")
    from services.gsc_opportunities import GscOpportunityImporter

    if payload is None:
        return {"success": False, "error": "Provide an inline payload"}
    try:
        return GscOpportunityImporter(STORE).import_opportunities(pid, payload)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
def list_gsc_opportunities(
    project_id: Optional[str] = None,
    limit: int = 50,
) -> Dict:
    """List GSC opportunities stored in Idea Lab, highest priority first."""
    pid = _require_project(project_id, "viewer", "list_gsc_opportunities")
    from services.gsc_opportunities import GscOpportunityImporter

    items = GscOpportunityImporter(STORE).list_opportunities(pid, limit=limit)
    return {"project_id": pid, "count": len(items), "items": items}


@mcp.tool()
def compile_cowrite(
    project_id: Optional[str] = None,
    topic: str = "",
    format: str = "newsletter",
    human_intro: str = "",
    human_take: str = "",
) -> Dict:
    """Compile a co-write brief into paste-ready HTML without creating a review."""
    pid = _require_project(project_id, "editor", "compile_cowrite")
    from services.co_write import CoWriteService

    return CoWriteService(STORE, project_manager=PROJECT_MANAGER).generate(
        pid,
        topic=topic,
        format=format,
        human_intro=human_intro,
        human_take=human_take,
    )


@mcp.tool()
def get_audit_log(
    project_id: Optional[str] = None,
    review_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 100,
) -> Dict:
    """Read the immutable workflow audit log."""
    from services.audit_log import list_audit_events

    principal = _current_mcp_principal()
    if project_id:
        pid = _require_project(project_id, "viewer", "get_audit_log")
        events = list_audit_events(
            STORE, project_id=pid, review_id=review_id, action=action, limit=limit
        )
        return {"project_id": pid, "count": len(events), "events": events}
    _assert_mcp_tool_allowed("get_audit_log")
    if principal.is_admin:
        events = list_audit_events(
            STORE, review_id=review_id, action=action, limit=limit
        )
        return {"count": len(events), "events": events}
    events = []
    for pid in principal.project_ids:
        events.extend(
            list_audit_events(
                STORE, project_id=pid, review_id=review_id, action=action, limit=limit
            )
        )
    return {"count": len(events), "events": events}


@mcp.tool()
def get_weekly_approval_pack(project_id: Optional[str] = None) -> Dict:
    """Cross-project weekly approval pack grouped by project."""
    principal = _current_mcp_principal()
    from services.weekly_approval_pack import WeeklyApprovalPackService

    if project_id:
        pid = _require_project(project_id, "viewer", "get_weekly_approval_pack")
        project_ids = [pid]
    elif principal.is_admin:
        _assert_mcp_tool_allowed("get_weekly_approval_pack")
        project_ids = None
    else:
        _assert_mcp_tool_allowed("get_weekly_approval_pack")
        project_ids = list(principal.project_ids)
        if not project_ids:
            return {"projects": [], "totals": {"projects": 0, "pending": 0, "handoff": 0}}
    return WeeklyApprovalPackService(
        project_manager=PROJECT_MANAGER,
        store=STORE,
        feedback_manager=FEEDBACK_MANAGER,
    ).build_pack(project_ids=project_ids)


# ===================================================================
# HEALTH / STATUS
# ===================================================================


@mcp.tool()
def get_system_status() -> Dict:
    """Get system health and configuration status.

    Returns service availability, project count, and pipeline summary.
    Scoped tokens never report an out-of-scope ``current_project``.
    """
    _assert_mcp_tool_allowed("get_system_status")
    principal = _current_mcp_principal()
    projects = PROJECT_MANAGER.list_projects()
    current = _resolve_in_scope_current_project(principal)
    if not principal.is_admin:
        allowed = set(principal.project_ids)
        projects = [project for project in projects if project.project_id in allowed]
        if len(principal.project_ids) == 1:
            pid = principal.project_ids[0]
            reviews = STORE.list_review_records(project_id=pid)
            stats = {
                "total": len(reviews),
                "pending": sum(1 for r in reviews if r.get("status") == "pending_review"),
                "approved": sum(1 for r in reviews if r.get("status") == "approved"),
                "scheduled": sum(1 for r in reviews if r.get("status") == "scheduled"),
                "rejected": sum(1 for r in reviews if r.get("status") in {"declined", "rejected"}),
            }
            job_stats = {"total": len(STORE.list_job_records(project_id=pid, limit=1000))}
        else:
            stats = {"total": None}
            job_stats = {"total": None}
    else:
        stats = FEEDBACK_MANAGER.get_stats()
        job_stats = STORE.get_job_stats()

    has_anthropic = bool(os.environ.get("ANTHROPIC_API_KEY"))
    has_openai = bool(os.environ.get("OPENAI_API_KEY"))
    has_typefully = bool(os.environ.get("TYPEFULLY_API_KEY"))

    return {
        "status": "ok",
        "project_count": len(projects),
        "current_project": current.project_id if current else None,
        "pipeline": stats,
        "job_queue": job_stats,
        "llm_available": has_anthropic or has_openai,
        "publishing_available": has_typefully,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _parse_args():
    parser = argparse.ArgumentParser(description="Draper MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport mode (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9000,
        help="Port for streamable-http transport (default: 9000)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for streamable-http transport (default: 127.0.0.1)",
    )
    return parser.parse_args()


def main():
    args = _parse_args()
    if args.transport == "streamable-http":
        has_env_token = bool(
            os.environ.get("DRAPER_MCP_TOKEN")
            or os.environ.get("DRAPER_MCP_ADMIN_TOKEN")
            or os.environ.get("DRAPER_DASHBOARD_TOKEN")
            or os.environ.get("DASHBOARD_API_TOKEN")
        )
        has_stored_mcp_token = any(
            token.get("mcp_enabled") and not token.get("revoked_at")
            for token in STORE.list_access_tokens()
        )
        if not has_env_token and not has_stored_mcp_token:
            raise RuntimeError(
                "Refusing to start streamable-http MCP without a bearer token. "
                "Set DRAPER_MCP_TOKEN with DRAPER_MCP_PROJECT_ID, set "
                "DRAPER_MCP_ADMIN_TOKEN, or create a project token with mcp_enabled."
            )
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
