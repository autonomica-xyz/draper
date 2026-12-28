"""Deterministic per-project Truth-Lint and claim-lock engine."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from services.truth_locks import TruthLockStore, normalize_truth_locks
from services.url_verifier import UrlVerifier, extract_http_urls

BANNED_CLAIM = "banned_claim"
REDACTION_LEAK = "redaction_leak"
UNATTRIBUTED_NUMBER = "unattributed_number"
URL_UNREACHABLE = "url_unreachable"
PRICING_MISMATCH = "pricing_mismatch"

MODES = ("promo", "market_commentary", "quote", "reply")
PROMO_ONLY_CODES = frozenset({PRICING_MISMATCH})

NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"\$\s?\d[\d,]*(?:\.\d+)?(?:\s?[kKmMbB])?"
    r"|\d+(?:\.\d+)?\s?%"
    r"|\d+(?:\.\d+)?\s?[kKmMbB]\b"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r")"
)


@dataclass
class LintFinding:
    code: str
    reason: str
    severity: str = "block"
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "code": self.code,
            "reason": self.reason,
            "severity": self.severity,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass
class LintResult:
    ok: bool
    mode: str
    findings: List[LintFinding] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "findings": [item.to_dict() for item in self.findings],
        }

    def blocking(self) -> List[LintFinding]:
        return [item for item in self.findings if item.severity == "block"]

    def summary(self) -> str:
        blocking = self.blocking()
        if not blocking:
            return "truth-lint passed"
        return "; ".join(f"{item.code}: {item.reason}" for item in blocking)


def resolve_mode(record_or_post: Optional[Dict[str, Any]] = None, explicit: str = "") -> str:
    if explicit and explicit.strip().lower() in MODES:
        return explicit.strip().lower()
    data = record_or_post or {}
    post = data.get("post_data") if "post_data" in data else data
    post = post or {}
    for key in ("lint_mode", "mode", "content_mode"):
        value = str(post.get(key) or data.get(key) or "").strip().lower()
        if value in MODES:
            return value
    kind = str(post.get("content_type") or post.get("kind") or "").strip().lower()
    if kind == "reply" or post.get("reply_to_url") or post.get("reply_to_post_id"):
        return "reply"
    if kind in {"quote", "quote_tweet", "quote-post"}:
        return "quote"
    if kind in {"commentary", "market_commentary", "news"}:
        return "market_commentary"
    return "promo"


def _flatten_fact_text(locks: Dict[str, Any]) -> str:
    chunks: List[str] = []
    for item in locks.get("approved_facts") or []:
        if isinstance(item, dict):
            chunks.append(str(item.get("text") or item.get("fact") or ""))
            for value in item.get("values") or []:
                chunks.append(str(value))
        else:
            chunks.append(str(item))
    for item in locks.get("pricing") or []:
        if isinstance(item, dict):
            chunks.extend(str(v) for v in item.values())
        else:
            chunks.append(str(item))
    return "\n".join(chunks)


def _source_blob(source_material: Optional[Sequence[Any]], extra: str = "") -> str:
    parts = [extra or ""]
    for item in source_material or []:
        if isinstance(item, dict):
            parts.append(str(item.get("content") or item.get("text") or item.get("body") or ""))
            parts.append(str(item.get("title") or ""))
        else:
            parts.append(str(getattr(item, "content", "") or item))
    return "\n".join(parts)


class TruthLintEngine:
    """Run claim-lock, redaction, number, and URL checks for one project."""

    def __init__(
        self,
        store: Any = None,
        url_verifier: Optional[UrlVerifier] = None,
        lock_store: Optional[TruthLockStore] = None,
    ):
        self.store = store
        self.lock_store = lock_store or (TruthLockStore(store) if store is not None else None)
        self.url_verifier = url_verifier

    def evaluate(
        self,
        content: str,
        *,
        project_id: str = "",
        mode: str = "",
        record: Optional[Dict[str, Any]] = None,
        source_material: Optional[Sequence[Any]] = None,
        locks: Optional[Dict[str, Any]] = None,
        verify_urls: Optional[bool] = None,
    ) -> LintResult:
        resolved_mode = resolve_mode(record, explicit=mode)
        resolved_locks = normalize_truth_locks(
            locks if locks is not None else (self.lock_store.get(project_id) if self.lock_store else {})
        )
        findings: List[LintFinding] = []
        text = content or ""
        lowered = text.lower()

        for claim in resolved_locks.get("banned_claims") or []:
            needle = str(claim).strip()
            if needle and needle.lower() in lowered:
                findings.append(
                    LintFinding(
                        BANNED_CLAIM,
                        f"Draft contains banned or retired claim {needle!r}",
                        severity="block",
                        detail={"claim": needle},
                    )
                )

        for term in resolved_locks.get("redaction_terms") or []:
            needle = str(term).strip()
            if needle and needle.lower() in lowered:
                findings.append(
                    LintFinding(
                        REDACTION_LEAK,
                        f"Draft contains internal-ops redaction term {needle!r}",
                        severity="block",
                        detail={"term": needle},
                    )
                )

        if resolved_mode == "promo":
            findings.extend(self._pricing_findings(text, resolved_locks))

        source_text = _source_blob(source_material, extra=_flatten_fact_text(resolved_locks))
        if source_material is None and self.store is not None and project_id:
            source_text = _source_blob(self._load_source_material(project_id), extra=source_text)
        number_severity = resolved_locks.get("unattributed_numbers") or "warn"
        # Live commentary, quotes, and replies never hard-block on unattributed
        # numbers; promo mode honors the project's warn vs block setting.
        if resolved_mode != "promo":
            number_severity = "warn"
        for match in NUMBER_RE.finditer(text):
            token = re.sub(r"\s+", "", match.group(0))
            raw = match.group(0)
            if raw in source_text or token in source_text or match.group(0) in source_text:
                continue
            findings.append(
                LintFinding(
                    UNATTRIBUTED_NUMBER,
                    f"Numeric metric {raw!r} is not in source material or approved facts",
                    severity="block" if number_severity == "block" else "warn",
                    detail={"metric": raw},
                )
            )

        should_verify = resolved_locks.get("url_verify", True) if verify_urls is None else verify_urls
        if should_verify:
            timeout = float(resolved_locks.get("url_timeout_seconds") or 3.0)
            verifier = self.url_verifier or UrlVerifier(timeout=timeout)
            for result in verifier.check_urls(extract_http_urls(text)):
                if not result.ok:
                    findings.append(
                        LintFinding(
                            URL_UNREACHABLE,
                            f"Outbound URL {result.url} failed verification ({result.reason})",
                            severity="block",
                            detail=result.to_dict(),
                        )
                    )

        blocking = [item for item in findings if item.severity == "block"]
        return LintResult(ok=not blocking, mode=resolved_mode, findings=findings)

    def evaluate_record(self, record: Dict[str, Any], **kwargs: Any) -> LintResult:
        post = record.get("post_data") or {}
        return self.evaluate(
            str(post.get("content") or ""),
            project_id=str(record.get("project_id") or post.get("project_id") or ""),
            mode=str(kwargs.get("mode") or ""),
            record=record,
            source_material=kwargs.get("source_material"),
            locks=kwargs.get("locks"),
            verify_urls=kwargs.get("verify_urls"),
        )

    def _pricing_findings(self, text: str, locks: Dict[str, Any]) -> List[LintFinding]:
        findings: List[LintFinding] = []
        pricing = locks.get("pricing") or []
        if not pricing:
            return findings
        approved_prices = []
        for item in pricing:
            if isinstance(item, dict):
                approved_prices.extend(str(v) for v in item.values() if v)
            else:
                approved_prices.append(str(item))
        dollar_hits = re.findall(r"\$\s?\d[\d,]*(?:\.\d+)?", text or "")
        approved_blob = " ".join(approved_prices)
        for hit in dollar_hits:
            compact = hit.replace(" ", "")
            if compact not in approved_blob.replace(" ", "") and hit not in approved_blob:
                findings.append(
                    LintFinding(
                        PRICING_MISMATCH,
                        f"Promo draft cites price {hit!r} that is not in the approved pricing registry",
                        severity="block",
                        detail={"price": hit},
                    )
                )
        return findings

    def _load_source_material(self, project_id: str) -> List[Any]:
        lister = getattr(self.store, "list_source_material_records", None) or getattr(
            self.store, "list_source_material", None
        )
        if not callable(lister):
            return []
        try:
            return list(lister(project_id=project_id) or [])
        except TypeError:
            try:
                return list(lister(project_id) or [])
            except Exception:
                return []
        except Exception:
            return []
