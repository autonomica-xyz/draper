"""Immutable workflow audit log for review-state and sensitive actions."""

from __future__ import annotations

import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}{value}" if prefix else value


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

AUDIT_ACTIONS = frozenset(
    {
        "approve",
        "schedule",
        "publish",
        "decline",
        "request_fix",
        "unquarantine",
        "mark_handoff",
        "truth_locks_update",
    }
)

_AUDIT_ACTOR: ContextVar[Optional[Dict[str, Any]]] = ContextVar("audit_actor", default=None)


def set_audit_actor(actor: Optional[Dict[str, Any]]) -> None:
    _AUDIT_ACTOR.set(actor)


def get_audit_actor() -> Optional[Dict[str, Any]]:
    return _AUDIT_ACTOR.get()


def actor_from_principal(principal: Any, *, transport: str = "") -> Dict[str, Any]:
    if principal is None:
        return {
            "actor_type": "human",
            "actor_id": "anonymous",
            "actor_name": "anonymous",
            "actor_role": "",
            "actor_scope": "",
        }
    token_id = str(getattr(principal, "token_id", "") or "")
    label = str(getattr(principal, "label", "") or token_id or "unknown")
    is_admin = bool(getattr(principal, "is_admin", False))
    scope = str(getattr(principal, "mcp_scope", "") or "")
    roles = getattr(principal, "project_roles", {}) or {}
    role = "owner" if is_admin else (next(iter(roles.values()), "") if roles else "")
    transport = (transport or "").strip().lower()
    if transport == "cookie" or token_id in {"env-admin", "dev-local"}:
        actor_type = "human"
    elif token_id in {"local-mcp-admin", "local-mcp-project"}:
        actor_type = "agent_token"
    elif getattr(principal, "mcp_enabled", False) and token_id not in {"env-admin", "dev-local"}:
        actor_type = "agent_token"
    else:
        actor_type = "human" if transport != "header" else "agent_token"
    return {
        "actor_type": actor_type,
        "actor_id": token_id or label,
        "actor_name": label,
        "actor_role": role,
        "actor_scope": scope or ("full" if is_admin else ""),
    }


def record_audit_event(
    store: Any,
    *,
    action: str,
    project_id: Optional[str] = None,
    review_id: Optional[str] = None,
    actor: Optional[Dict[str, Any]] = None,
    from_status: str = "",
    to_status: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if store is None:
        return {}
    resolved = dict(actor or get_audit_actor() or actor_from_principal(None))
    event = {
        "event_id": new_id("aud_"),
        "ts": utc_now(),
        "action": str(action),
        "project_id": project_id,
        "review_id": review_id,
        "actor_type": resolved.get("actor_type") or "human",
        "actor_id": resolved.get("actor_id") or "",
        "actor_name": resolved.get("actor_name") or "",
        "actor_role": resolved.get("actor_role") or "",
        "actor_scope": resolved.get("actor_scope") or "",
        "from_status": from_status,
        "to_status": to_status,
        "metadata": metadata or {},
    }
    store.append_audit_event(event)
    return event


def list_audit_events(
    store: Any,
    *,
    project_id: Optional[str] = None,
    review_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    if store is None:
        return []
    return store.list_audit_events(
        project_id=project_id,
        review_id=review_id,
        action=action,
        limit=limit,
    )
