"""Two-pass generation with a cross-provider critic gate.

Pass 1 extracts and freezes concrete claims from source material.
Pass 2 drafts in brand voice using only those frozen claims.
Pass 3 runs deterministic PrePublishGate + Truth-Lint, then a critic
model (preferably a different provider). Failed drafts are rewritten up
to two times; still-failing drafts are quarantined instead of entering
the human review queue.

The pipeline is opt-in per project (``generation_pipeline.two_pass``)
so existing generate_batch callers stay unchanged.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence

from services.gate_metrics import record_gate_event
from services.publish_safety import evaluate_publish_safety

WriterFn = Callable[[str], str]
CriticFn = Callable[[str], str]

DEFAULT_SCORE_THRESHOLD = 7.0
MAX_REWRITE_ROUNDS = 2
NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"\$\s?\d[\d,]*(?:\.\d+)?(?:\s?[kKmMbB])?"
    r"|\d+(?:\.\d+)?\s?%"
    r"|\d+(?:\.\d+)?\s?[kKmMbB]\b"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r")"
)
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)

CRITIC_SCORE_KEYS = (
    "factual_grounding",
    "non_ai_voice",
    "brand_fit",
    "originality",
    "hook_strength",
)
KNOWN_REJECTION_TAGS = (
    "invented_number",
    "sounds_like_ai",
    "wrong_voice",
    "weak_cta",
    "repetitive",
    "weak_hook",
    "off_brand",
    "ungrounded",
)


def two_pass_enabled(project_manager: Any, project_id: str) -> bool:
    if project_manager is None or not project_id:
        return False
    try:
        settings = project_manager.get_project_settings(project_id) or {}
    except Exception:
        return False
    if not isinstance(settings, dict):
        return False
    pipeline = settings.get("generation_pipeline")
    if isinstance(pipeline, dict) and "two_pass" in pipeline:
        return bool(pipeline.get("two_pass"))
    return bool(settings.get("two_pass_generation") or settings.get("two_pass_enabled"))


def pipeline_config(project_manager: Any, project_id: str) -> Dict[str, Any]:
    settings: Dict[str, Any] = {}
    if project_manager is not None and project_id:
        try:
            settings = project_manager.get_project_settings(project_id) or {}
        except Exception:
            settings = {}
    raw = settings.get("generation_pipeline") if isinstance(settings, dict) else {}
    if not isinstance(raw, dict):
        raw = {}
    threshold = raw.get("critic_threshold", DEFAULT_SCORE_THRESHOLD)
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_SCORE_THRESHOLD
    retries = raw.get("max_rewrites", MAX_REWRITE_ROUNDS)
    try:
        retries = int(retries)
    except (TypeError, ValueError):
        retries = MAX_REWRITE_ROUNDS
    return {
        "two_pass": two_pass_enabled(project_manager, project_id),
        "critic_threshold": threshold,
        "max_rewrites": max(0, min(retries, 5)),
        "cross_provider": bool(raw.get("cross_provider", True)),
    }


def infer_provider(model: str, explicit: str = "") -> str:
    if explicit:
        return explicit.strip().lower()
    value = (model or "").strip().lower()
    if not value:
        return ""
    if "/" in value:
        return value.split("/", 1)[0]
    if value.startswith("claude") or "anthropic" in value:
        return "anthropic"
    if value.startswith("gpt") or value.startswith("o1") or value.startswith("o3"):
        return "openai"
    if "gemini" in value:
        return "gemini"
    if "glm" in value or value.startswith("zai"):
        return "zai"
    if "deepseek" in value:
        return "deepseek"
    return value


def reviewer_settings() -> Dict[str, str]:
    model = os.getenv("REVIEWER_LLM_MODEL", "").strip()
    provider = os.getenv("REVIEWER_LLM_PROVIDER", "").strip()
    writer_model = os.getenv("LLM_MODEL", "claude-3-5-sonnet-20241022")
    return {
        "reviewer_model": model,
        "reviewer_provider": infer_provider(model, provider),
        "writer_model": writer_model,
        "writer_provider": infer_provider(writer_model, os.getenv("LLM_PROVIDER", "")),
    }


def cross_provider_warning(config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    cfg = config or {}
    if not cfg.get("cross_provider", True):
        return None
    info = reviewer_settings()
    if not info["reviewer_model"] and not info["reviewer_provider"]:
        return (
            "REVIEWER_LLM_MODEL / REVIEWER_LLM_PROVIDER are unset; "
            "critic will reuse the writer provider"
        )
    if (
        info["reviewer_provider"]
        and info["writer_provider"]
        and info["reviewer_provider"] == info["writer_provider"]
    ):
        return (
            "Cross-provider critic mode is enabled but reviewer provider "
            f"{info['reviewer_provider']!r} matches the writer provider"
        )
    return None


def _source_item_fields(item: Any) -> Dict[str, str]:
    """Normalize Idea Lab / dict / object source items into text + citation fields."""
    if isinstance(item, dict):
        getter = item.get
    else:
        def getter(key, default=""):
            return getattr(item, key, default)
    parts = [
        str(getter("text_content") or ""),
        str(getter("note") or ""),
        str(getter("content") or ""),
        str(getter("text") or ""),
        str(getter("body") or ""),
        str(getter("title") or ""),
        str(getter("url") or ""),
        str(getter("source_attribution") or ""),
    ]
    text = "\n".join(part for part in parts if part.strip())
    source_id = str(
        getter("material_id") or getter("id") or getter("url") or getter("source_attribution") or ""
    )
    return {
        "text": text,
        "url": str(getter("url") or ""),
        "citation": str(getter("source_attribution") or getter("title") or source_id),
        "source_id": source_id,
    }


def extract_fact_pack(
    source_material: Optional[Sequence[Any]] = None,
    extra_text: str = "",
) -> Dict[str, Any]:
    """Deterministic Pass 1: freeze numbers, URLs, and source snippets."""
    claims: List[Dict[str, Any]] = []
    numbers: List[str] = []
    urls: List[str] = []
    citations: List[str] = []
    blobs: List[str] = [extra_text or ""]
    for item in source_material or []:
        fields = _source_item_fields(item)
        text = fields["text"]
        source_id = fields["source_id"]
        blobs.append(text)
        if fields["citation"] and fields["citation"] not in citations:
            citations.append(fields["citation"])
        if fields["url"] and fields["url"] not in urls:
            urls.append(fields["url"])
            claims.append({"text": fields["url"], "kind": "url", "source": source_id})
        for match in NUMBER_RE.finditer(text):
            token = match.group(0)
            if token not in numbers:
                numbers.append(token)
            claims.append({"text": token, "kind": "number", "source": source_id})
        for match in URL_RE.finditer(text):
            url = match.group(0).rstrip(".,);")
            if url not in urls:
                urls.append(url)
            claims.append({"text": url, "kind": "url", "source": source_id})
    combined = "\n".join(blobs)
    for match in NUMBER_RE.finditer(extra_text or ""):
        token = match.group(0)
        if token not in numbers:
            numbers.append(token)
    for match in URL_RE.finditer(extra_text or ""):
        url = match.group(0).rstrip(".,);")
        if url not in urls:
            urls.append(url)
    return {
        "claims": claims,
        "numbers": numbers,
        "urls": urls,
        "citations": citations,
        "source_text": combined,
        "frozen": True,
    }


def invented_numbers(draft: str, fact_pack: Dict[str, Any]) -> List[str]:
    source = fact_pack.get("source_text") or ""
    allowed = set(fact_pack.get("numbers") or [])
    invented = []
    for match in NUMBER_RE.finditer(draft or ""):
        raw = match.group(0)
        compact = re.sub(r"\s+", "", raw)
        if raw in allowed or compact in source or raw in source:
            continue
        invented.append(raw)
    return invented


def parse_critic_payload(raw: str) -> Dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        data = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    scores_in = data.get("scores") if isinstance(data.get("scores"), dict) else data
    scores = {}
    for key in CRITIC_SCORE_KEYS:
        try:
            scores[key] = float(scores_in.get(key, 0) or 0)
        except (TypeError, ValueError):
            scores[key] = 0.0
    overall = data.get("overall")
    try:
        overall = float(overall) if overall is not None else (
            sum(scores.values()) / len(scores) if scores else 0.0
        )
    except (TypeError, ValueError):
        overall = sum(scores.values()) / len(scores) if scores else 0.0
    tags = []
    for tag in data.get("rejection_tags") or data.get("tags") or []:
        value = str(tag).strip().lower()
        if value and value not in tags:
            tags.append(value)
    return {
        "scores": scores,
        "overall": overall,
        "rejection_tags": tags,
        "feedback": str(data.get("feedback") or data.get("notes") or ""),
        "raw": data,
    }


class GenerationPipeline:
    def __init__(
        self,
        *,
        store: Any = None,
        project_manager: Any = None,
        feedback_manager: Any = None,
        writer: Optional[WriterFn] = None,
        critic: Optional[CriticFn] = None,
        fact_extractor: Optional[Callable[..., Dict[str, Any]]] = None,
    ):
        self.store = store
        self.project_manager = project_manager
        self.feedback_manager = feedback_manager
        self.writer = writer
        self.critic = critic
        self.fact_extractor = fact_extractor or extract_fact_pack

    def run(
        self,
        project_id: str,
        *,
        platform: str = "twitter",
        content_type: str = "post",
        source_material: Optional[Sequence[Any]] = None,
        brand_voice: str = "",
        extra_instructions: str = "",
        recent_posts: Optional[Sequence[str]] = None,
        enqueue_review: bool = True,
        channel: str = "PIPELINE",
    ) -> Dict[str, Any]:
        config = pipeline_config(self.project_manager, project_id)
        warning = cross_provider_warning(config)
        fact_pack = self.fact_extractor(source_material)
        draft = self._draft(fact_pack, platform, content_type, brand_voice, extra_instructions)
        rounds = 0
        last_critic: Dict[str, Any] = {}
        last_safety: Dict[str, Any] = {}
        rejection_tags: List[str] = []

        while True:
            invented = invented_numbers(draft, fact_pack)
            record = {
                "project_id": project_id,
                "post_data": {
                    "project_id": project_id,
                    "platform": platform,
                    "content_type": content_type,
                    "content": draft,
                    "lint_mode": "quote" if content_type == "quote" else "",
                },
            }
            last_safety = evaluate_publish_safety(
                record,
                store=self.store,
                platform=platform,
                verify_urls=False,
            )
            deterministic_ok = bool(last_safety.get("ok")) and not invented
            if invented:
                rejection_tags = ["invented_number"]
            elif not last_safety.get("ok"):
                rejection_tags = [
                    v.get("code")
                    for v in (last_safety.get("gate") or {}).get("violations") or []
                    if v.get("code")
                ]
                for finding in (last_safety.get("truth_lint") or {}).get("findings") or []:
                    if finding.get("severity") == "block" and finding.get("code"):
                        rejection_tags.append(finding["code"])
            else:
                last_critic = self._critique(
                    draft,
                    fact_pack=fact_pack,
                    recent_posts=recent_posts or [],
                    brand_voice=brand_voice,
                )
                rejection_tags = list(last_critic.get("rejection_tags") or [])
                deterministic_ok = last_critic.get("overall", 0) >= config["critic_threshold"]
                if not deterministic_ok and not rejection_tags:
                    rejection_tags = ["below_threshold"]

            if deterministic_ok:
                record_gate_event(
                    self.store,
                    project_id=project_id,
                    passed=True,
                    source="two_pass",
                    detail={"rounds": rounds, "critic": last_critic},
                )
                review = None
                if enqueue_review and self.feedback_manager is not None:
                    post = {
                        "project_id": project_id,
                        "platform": platform,
                        "content_type": content_type,
                        "content": draft,
                        "fact_pack": fact_pack,
                        "critic": last_critic,
                    }
                    review = self.feedback_manager.add_for_review(post, channel=channel)
                return {
                    "success": True,
                    "quarantined": False,
                    "content": draft,
                    "fact_pack": fact_pack,
                    "critic": last_critic,
                    "safety": last_safety,
                    "rounds": rounds,
                    "review_id": (review or {}).get("review_id"),
                    "warning": warning,
                }

            if rounds >= config["max_rewrites"]:
                break
            rounds += 1
            draft = self._rewrite(
                draft,
                fact_pack=fact_pack,
                feedback=last_critic.get("feedback") or last_safety.get("reason") or "",
                rejection_tags=rejection_tags,
                brand_voice=brand_voice,
            )

        record_gate_event(
            self.store,
            project_id=project_id,
            passed=False,
            rejection_tags=rejection_tags,
            source="two_pass",
            detail={"rounds": rounds, "critic": last_critic, "safety": last_safety},
        )
        quarantined = None
        if self.feedback_manager is not None:
            quarantined = self.feedback_manager.add_for_review(
                {
                    "project_id": project_id,
                    "platform": platform,
                    "content_type": content_type,
                    "content": draft,
                    "quarantine_reason": rejection_tags,
                    "critic": last_critic,
                },
                channel=channel,
            )
            quarantined["status"] = "quarantined"
            quarantined["quarantined"] = True
            store = self.store or getattr(self.feedback_manager, "store", None)
            if store is not None:
                store.save_review_record(quarantined)
        return {
            "success": False,
            "quarantined": True,
            "content": draft,
            "fact_pack": fact_pack,
            "critic": last_critic,
            "safety": last_safety,
            "rounds": rounds,
            "rejection_tags": rejection_tags,
            "review_id": (quarantined or {}).get("review_id"),
            "warning": warning,
            "error": "Draft failed critic gate after max rewrites",
        }

    def _draft(
        self,
        fact_pack: Dict[str, Any],
        platform: str,
        content_type: str,
        brand_voice: str,
        extra: str,
    ) -> str:
        prompt = (
            "Write a {platform} {content_type} in the brand voice below.\n"
            "Use ONLY the frozen claims. Do not invent numbers, prices, or URLs.\n"
            "FROZEN CLAIMS:\n{claims}\n\n"
            "FROZEN SOURCE TEXT:\n{source_text}\n\n"
            "CITATIONS:\n{citations}\n\n"
            "BRAND VOICE:\n{voice}\n\n"
            "{extra}\n"
            "Return only the post copy."
        ).format(
            platform=platform,
            content_type=content_type,
            claims=json.dumps(
                {
                    "numbers": fact_pack.get("numbers"),
                    "urls": fact_pack.get("urls"),
                    "claims": fact_pack.get("claims"),
                },
                indent=2,
            ),
            source_text=fact_pack.get("source_text") or "",
            citations=json.dumps(fact_pack.get("citations") or [], indent=2),
            voice=brand_voice or "(default)",
            extra=extra or "",
        )
        if self.writer is None:
            raise RuntimeError("GenerationPipeline requires a writer callable")
        return str(self.writer(prompt) or "").strip()

    def _rewrite(
        self,
        draft: str,
        *,
        fact_pack: Dict[str, Any],
        feedback: str,
        rejection_tags: Sequence[str],
        brand_voice: str,
    ) -> str:
        prompt = (
            "Rewrite the draft using the critic feedback. Keep frozen claims only.\n"
            "DRAFT:\n{draft}\n\nFEEDBACK:\n{feedback}\nTAGS: {tags}\n"
            "FROZEN NUMBERS: {numbers}\n"
            "FROZEN SOURCE TEXT:\n{source_text}\n"
            "CITATIONS:\n{citations}\n"
            "VOICE:\n{voice}\n"
            "Return only the rewritten copy."
        ).format(
            draft=draft,
            feedback=feedback,
            tags=", ".join(rejection_tags),
            numbers=", ".join(fact_pack.get("numbers") or []),
            source_text=fact_pack.get("source_text") or "",
            citations=", ".join(fact_pack.get("citations") or []),
            voice=brand_voice or "(default)",
        )
        if self.writer is None:
            return draft
        rewritten = str(self.writer(prompt) or "").strip()
        return rewritten or draft

    def _critique(
        self,
        draft: str,
        *,
        fact_pack: Dict[str, Any],
        recent_posts: Sequence[str],
        brand_voice: str,
    ) -> Dict[str, Any]:
        prompt = (
            "Score this draft from 0-10 on factual_grounding, non_ai_voice, "
            "brand_fit, originality, hook_strength. Return JSON with keys "
            "scores, overall, rejection_tags, feedback.\n"
            "Allowed rejection_tags include invented_number, sounds_like_ai, "
            "wrong_voice, weak_cta, repetitive, weak_hook, off_brand, ungrounded.\n"
            "DRAFT:\n{draft}\nFROZEN:\n{frozen}\nRECENT POSTS:\n{recent}\nVOICE:\n{voice}"
        ).format(
            draft=draft,
            frozen=json.dumps(fact_pack.get("numbers") or []),
            recent="\n---\n".join(list(recent_posts)[:30]),
            voice=brand_voice or "(default)",
        )
        if self.critic is None:
            # Deterministic fallback: pass if no invented numbers remain.
            invented = invented_numbers(draft, fact_pack)
            scores = {key: 8.0 for key in CRITIC_SCORE_KEYS}
            tags = ["invented_number"] if invented else []
            if invented:
                scores["factual_grounding"] = 2.0
            overall = sum(scores.values()) / len(scores)
            return {
                "scores": scores,
                "overall": overall,
                "rejection_tags": tags,
                "feedback": "deterministic critic fallback",
            }
        return parse_critic_payload(self.critic(prompt))


def default_writer_from_generator(generator: Any) -> WriterFn:
    def _write(prompt: str) -> str:
        return generator._call_llm(prompt, max_tokens=800)

    return _write


def default_critic_from_env() -> Optional[CriticFn]:
    model = os.getenv("REVIEWER_LLM_MODEL", "").strip()
    if not model:
        return None

    def _critic(prompt: str) -> str:
        from litellm import completion

        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 600,
        }
        provider = os.getenv("REVIEWER_LLM_PROVIDER", "").strip()
        api_key = None
        if provider:
            env_key = {
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
                "gemini": "GEMINI_API_KEY",
                "zai": "ZAI_API_KEY",
                "deepseek": "DEEPSEEK_API_KEY",
            }.get(provider.lower())
            if env_key:
                api_key = os.getenv(env_key)
        if api_key:
            kwargs["api_key"] = api_key
        response = completion(**kwargs)
        return str(response.choices[0].message.content or "")

    return _critic


__all__ = [
    "CRITIC_SCORE_KEYS",
    "DEFAULT_SCORE_THRESHOLD",
    "GenerationPipeline",
    "KNOWN_REJECTION_TAGS",
    "MAX_REWRITE_ROUNDS",
    "cross_provider_warning",
    "default_critic_from_env",
    "default_writer_from_generator",
    "extract_fact_pack",
    "infer_provider",
    "invented_numbers",
    "parse_critic_payload",
    "pipeline_config",
    "reviewer_settings",
    "two_pass_enabled",
]
