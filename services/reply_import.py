"""Import reply targets and reply feedback logs into Draper.

Two import paths (CLI + MCP), both project-scoped:

* ``import_reply_targets`` -- load a target list
  (``[{"url": ..., "reply": ...}, ...]`` or two-element
  ``[url, suggested_reply]`` tuples) into the project's ``reply_targets``.
* ``import_feedback_log`` -- load a reply feedback log (replies that
  were approved / edited / killed) into Draper as reply review records with ``kind=reply`` learning tags,
  so ``mine_feedback_learning`` includes reply feedback. Edit diffs are
  stored on the feedback history entry.
"""

from __future__ import annotations

import difflib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from services.content_workflow import extract_negative_tags
from services.reply_guardrails import REPLY_CONTENT_TYPE

_ACCEPTED_URL_KEYS = ("reply_to_url", "target_url", "url", "link")
_ACCEPTED_TEXT_KEYS = ("suggested_reply", "reply", "text", "note")
_ACCEPTED_AUTHOR_KEYS = ("reply_target_author", "author", "author_handle", "handle")
_ACCEPTED_ID_KEYS = ("reply_to_post_id", "target_post_id", "post_id", "id")


def _load_source(source: Union[str, Path, list, dict]) -> Any:
    """Accept a filesystem path, a JSON string, or an already-parsed object."""
    if isinstance(source, (list, dict)):
        return source
    path = Path(source)
    if path.exists():
        text = path.read_text()
    else:
        text = str(source)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # JSONL fallback: one JSON object per line.
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
        return items


def _first_key(entry: Dict[str, Any], keys: Tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        value = entry.get(key)
        if value not in (None, ""):
            return value
    return default


def _entry_to_target(entry: Union[Dict, List, Tuple]) -> Optional[Dict[str, Any]]:
    """Normalize one raw entry (dict or ``[url, reply]`` pair) to a target."""
    if isinstance(entry, dict):
        url = _first_key(entry, _ACCEPTED_URL_KEYS)
        if not url:
            return None
        return {
            "target_url": str(url),
            "suggested_reply": str(_first_key(entry, _ACCEPTED_TEXT_KEYS, "") or ""),
            "author_handle": str(_first_key(entry, _ACCEPTED_AUTHOR_KEYS, "") or ""),
            "target_post_id": str(_first_key(entry, _ACCEPTED_ID_KEYS, "") or ""),
        }
    if isinstance(entry, (list, tuple)) and len(entry) >= 1:
        url = entry[0]
        if not url:
            return None
        reply = entry[1] if len(entry) > 1 else ""
        return {
            "target_url": str(url),
            "suggested_reply": str(reply or ""),
            "author_handle": "",
            "target_post_id": "",
        }
    return None


def import_reply_targets(
    store,
    project_id: str,
    source: Union[str, Path, list, dict],
    *,
    source_label: str = "import",
) -> Dict[str, Any]:
    """Import a reply-target list for one project.

    Entries already present (same ``target_url``) are skipped, so the
    import is idempotent.
    """
    data = _load_source(source)
    if isinstance(data, dict):
        data = data.get("targets") or data.get("items") or data.get("entries") or []
    if not isinstance(data, list):
        raise ValueError("Reply target source must be a list (or {'targets': [...]})")

    imported = 0
    skipped = 0
    target_ids: List[str] = []
    for raw in data:
        target = _entry_to_target(raw)
        if target is None:
            skipped += 1
            continue
        if store.find_reply_target_by_url(project_id, target["target_url"]):
            skipped += 1
            continue
        record = {
            "project_id": project_id,
            "source": source_label,
            "platform": "twitter",
            "target_url": target["target_url"],
            "target_post_id": target["target_post_id"] or None,
            "author_handle": target["author_handle"] or None,
            "status": "new",
            "suggested_reply": target["suggested_reply"],
        }
        store.save_reply_target_record(record)
        saved = store.find_reply_target_by_url(project_id, target["target_url"])
        imported += 1
        if saved:
            target_ids.append(saved["target_id"])
    return {"imported": imported, "skipped": skipped, "target_ids": target_ids}


def _unified_diff(before: str, after: str) -> str:
    diff = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        (after or "").splitlines(keepends=True),
        fromfile="draft",
        tofile="edited",
    )
    return "".join(diff)


def _entry_status(entry: Dict[str, Any]) -> str:
    action = str(entry.get("action") or entry.get("outcome") or "").strip().lower()
    if action in ("killed", "kill", "declined", "rejected"):
        return "declined"
    if action in ("edited", "edit", "needs_work"):
        return "edited"
    return "approved"


def import_feedback_log(
    feedback_manager,
    store,
    project_id: str,
    source: Union[str, Path, list, dict],
    *,
    channel: str = "import:feedback-log",
) -> Dict[str, Any]:
    """Import a reply feedback log as reply review records (kind=reply).

    Each entry becomes a review record with ``content_type=reply`` and the
    reply target fields, plus feedback history entries whose
    ``learning_tags`` include ``kind=reply``:

    * ``approved``  -> history entry to_status=approved (positive)
    * ``edited``    -> history entry to_status=needs_work with the edit
      diff + reason, then to_status=approved with the edited content
    * ``killed``    -> record declined with the reason (negative tags)

    This makes ``mine_feedback_learning`` pick reply feedback up exactly
    like dashboard-reviewed content.
    """
    data = _load_source(source)
    if isinstance(data, dict):
        data = data.get("entries") or data.get("items") or data.get("replies") or []
    if not isinstance(data, list):
        raise ValueError("Feedback log source must be a list (or {'entries': [...]})")

    imported = 0
    skipped = 0
    review_ids: List[str] = []
    for raw in data:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        target = _entry_to_target(raw)
        if target is None or not (
            raw.get("content")
            or raw.get("final_content")
            or raw.get("draft")
            or raw.get("edited_content")
        ):
            skipped += 1
            continue

        draft = str(raw.get("draft") or raw.get("content") or "")
        final_content = str(
            raw.get("final_content") or raw.get("edited_content") or raw.get("content") or draft
        )
        outcome = _entry_status(raw)
        reason = str(raw.get("reason") or raw.get("feedback") or "")
        created_at = str(raw.get("timestamp") or raw.get("created_at") or "") or None

        post_data = {
            "project_id": project_id,
            "platform": "twitter",
            "content_type": REPLY_CONTENT_TYPE,
            "content": final_content,
            "reply_to_url": target["target_url"],
            "reply_to_post_id": target["target_post_id"] or "",
            "reply_target_author": target["author_handle"].lstrip("@"),
            "kind": "reply",
        }
        record = feedback_manager.add_for_review(post_data, channel=channel)
        review_id = record.get("review_id")
        review_ids.append(review_id)

        history: List[Dict[str, Any]] = []
        tags_negative = extract_negative_tags(reason) if reason else []

        def _history(to_status: str, feedback: str, tags: List[str], **extra) -> Dict[str, Any]:
            entry = {
                "timestamp": created_at or datetime.now(timezone.utc).isoformat(),
                "from_status": "pending_review",
                "to_status": to_status,
                "feedback": feedback,
                "learning_tags": ["kind=reply", *tags],
                "auto_fix_applied": False,
            }
            entry.update(extra)
            return entry

        if outcome == "declined":
            history.append(_history("declined", reason or "Killed", tags_negative))
            record["status"] = "declined"
            record["declined_at"] = created_at or datetime.now(timezone.utc).isoformat()
        elif outcome == "edited":
            edit_diff = _unified_diff(draft, final_content)
            history.append(
                _history(
                    "needs_work",
                    reason or "Edited before sending",
                    tags_negative,
                    edit_diff=edit_diff,
                )
            )
            history.append(_history("approved", "Edited reply approved and sent", []))
            record["status"] = "approved"
            record["approved_at"] = created_at or datetime.now(timezone.utc).isoformat()
            record["edit_diff"] = edit_diff
        else:
            history.append(_history("approved", reason or "Approved", []))
            record["status"] = "approved"
            record["approved_at"] = created_at or datetime.now(timezone.utc).isoformat()

        record["feedback_history"] = history
        record["feedback"] = reason or None
        if created_at:
            record["created_at"] = created_at
        # Persist through the store's public API (the private single-record
        # save on FeedbackManager is reserved for ReviewWorkflowService).
        feedback_manager.store.save_review_record(record)

        # Link back to a stored target so target lists show usage state.
        if store is not None:
            existing = store.find_reply_target_by_url(project_id, target["target_url"])
            if existing:
                existing["status"] = "replied"
                store.save_reply_target_record(existing)

        imported += 1

    return {"imported": imported, "skipped": skipped, "review_ids": review_ids}


__all__ = ["import_feedback_log", "import_reply_targets"]
