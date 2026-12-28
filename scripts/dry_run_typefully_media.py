#!/usr/bin/env python3
"""Dry run: LinkedIn carousel -> Typefully PDF document media (mock HTTP).

Verifies the hard requirement that LinkedIn teach carousels publish to
Typefully as ONE PDF document media entry -- never as N loose PNG album
images. All HTTP is mocked; nothing
touches live Typefully drafts.

Assertions:
  1. publish_record resolves exactly ONE local .pdf media_url for a
     LinkedIn carousel record (via services/media_resolution.py).
  2. The Typefully media upload request JSON uses the "file_name" key.
  3. The presigned S3 PUT carries NO Content-Type header.
  4. The draft payload carries exactly one media_ids entry.
  5. A LinkedIn carousel without any PDF publishes with NO media (warning),
     i.e. it never falls back to attaching PNGs.
  6. Non-LinkedIn records still publish without media attachments.

Run: python scripts/dry_run_typefully_media.py
"""

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from integrations.publishing_provider import PublishRequest, PublishResult  # noqa: E402
from services.publishing_service import ProjectPublishingService  # noqa: E402


# ---------------------------------------------------------------------------
# Tiny assertion harness
# ---------------------------------------------------------------------------

FAILURES: List[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


# ---------------------------------------------------------------------------
# HTTP mocks at the requests boundary of the Typefully provider
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)
        self.content = self.text.encode()

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class RequestsStub:
    """Drop-in stand-in for the requests module used by typefully_provider."""

    class exceptions:  # noqa: N801 - mirrors the requests namespace
        HTTPError = RuntimeError

    def __init__(self, recorder: "HttpRecorder"):
        self._recorder = recorder

    def post(self, url, **kwargs):
        if "/media/upload" in url:
            self._recorder.upload_posts.append({"url": url, **kwargs})
            return FakeResponse(
                200,
                {
                    "media_id": "media_pdf_1",
                    "upload_url": "https://s3.example.com/presigned-upload?X-Amz-Signature=abc",
                },
            )
        if "/drafts" in url:
            self._recorder.draft_posts.append({"url": url, **kwargs})
            return FakeResponse(200, {"id": "draft_dry_run_1"})
        return FakeResponse(404, {"error": f"unexpected POST {url}"})

    def put(self, url, **kwargs):
        self._recorder.s3_puts.append({"url": url, **kwargs})
        return FakeResponse(200, {})

    def get(self, url, **kwargs):
        self._recorder.status_gets.append({"url": url, **kwargs})
        if "/media/" in url:
            return FakeResponse(200, {"status": "ready"})
        return FakeResponse(404, {"error": f"unexpected GET {url}"})


class HttpRecorder:
    """Records requests.post/put/get calls made by typefully_provider."""

    def __init__(self):
        self.upload_posts: List[Dict] = []
        self.s3_puts: List[Dict] = []
        self.status_gets: List[Dict] = []
        self.draft_posts: List[Dict] = []
        self.stub = RequestsStub(self)


# ---------------------------------------------------------------------------
# Stub project layer for ProjectPublishingService
# ---------------------------------------------------------------------------


class StubProjectManager:
    """Just enough surface for ProjectContextService + ProjectSecretService."""

    store = None

    def get_project(self, project_id):
        return None

    def verify_project_match(self, post_data_project_id, project_id):
        if post_data_project_id != project_id:
            raise ValueError("project mismatch")

    def get_project_settings(self, project_id):
        return {
            "social_profiles": [
                {
                    "platform": "linkedin",
                    "enabled": True,
                    "provider": "typefully",
                    "account_id": "typefully_42_linkedin",
                },
                {
                    "platform": "twitter",
                    "enabled": True,
                    "provider": "typefully",
                    "account_id": "typefully_42_twitter",
                },
            ]
        }

    def get_provider_mapping(self, project_id):
        return {"linkedin": "typefully", "twitter": "typefully"}

    def get_project_secrets(self, project_id):
        return {}


def build_service(data_dir: Path) -> ProjectPublishingService:
    return ProjectPublishingService(
        StubProjectManager(),
        data_dir=str(data_dir),
    )


class CapturingManager:
    def __init__(self):
        self.captured: PublishRequest = None

    def publish(self, request: PublishRequest, provider_name=None) -> PublishResult:
        self.captured = request
        return PublishResult(
            success=True, draft_id="dry_run", provider=provider_name or "typefully"
        )


def write_pdf(data_dir: Path, generation_id: str) -> Path:
    pdf_path = data_dir / "media" / "carousels" / generation_id / f"{generation_id}.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4 dry-run carousel export\n")
    return pdf_path


def linkedin_record(media: Any) -> Dict:
    return {
        "review_id": "2026-01-01T09:00:00.000000",
        "project_id": "acme",
        "status": "approved",
        "post_data": {
            "content": "5 Ways AI Agents Fail: a teach carousel for engineering teams",
            "platform": "linkedin",
            "publish_channel": "linkedin",
            "content_type": "carousel",
            "project_id": "acme",
        },
        "media": media,
    }


# ---------------------------------------------------------------------------
# Stage 1: publish_record resolves ONE .pdf media_url
# ---------------------------------------------------------------------------


def stage_publish_record(tmp: Path) -> PublishRequest:
    print("\nStage 1: publish_record -> PublishRequest.media_urls")
    generation_id = "gen_li_001"
    pdf_path = write_pdf(tmp, generation_id)

    service = build_service(tmp)
    capturing = CapturingManager()
    ProjectPublishingService.build_manager = lambda self, project_id=None: capturing

    record = linkedin_record(
        {
            "carousels": [
                {
                    "type": "carousel",
                    "platform": "linkedin",
                    "generation_id": generation_id,
                    "gamma_url": "https://gamma.app/docs/gen-li-001",
                    "export_url": "https://gamma.app/docs/gen-li-001/pdf",
                    "num_cards": 7,
                    "created_at": "2026-02-06T15:00:00+00:00",
                    # no pdf_path on the entry: resolver must find the
                    # canonical archived export on disk
                }
            ],
            "visual_prop": {"type": "visual_prop", "image_path": "x.png"},
        }
    )
    attempt = service.publish_record(record, platform="linkedin")
    check("publish succeeded (dry run)", attempt.result.success)
    check(
        "LinkedIn carousel -> exactly one media_url",
        len(capturing.captured.media_urls or []) == 1,
        f"media_urls={capturing.captured.media_urls!r}",
    )
    check(
        "the single media_url is a .pdf on disk",
        bool(capturing.captured.media_urls)
        and capturing.captured.media_urls[0].endswith(".pdf")
        and Path(capturing.captured.media_urls[0]).is_file(),
        f"media_urls={capturing.captured.media_urls!r}",
    )
    check(
        "resolved to the canonical archived export path",
        bool(capturing.captured.media_urls) and Path(capturing.captured.media_urls[0]) == pdf_path,
        f"expected {pdf_path}",
    )
    check(
        "LinkedIn document post is not empty",
        bool(capturing.captured.content),
    )
    return capturing.captured


def stage_pdf_path_preference(tmp: Path) -> None:
    print("\nStage 1b: existing pdf_path on the record wins")
    stale_id = "gen_li_000"
    fresh_id = "gen_li_001"
    write_pdf(tmp, stale_id)  # canonical path of the older entry
    preferred = write_pdf(tmp, fresh_id)

    service = build_service(tmp)
    capturing = CapturingManager()
    ProjectPublishingService.build_manager = lambda self, project_id=None: capturing

    record = linkedin_record(
        [
            {
                "type": "carousel",
                "platform": "linkedin",
                "generation_id": stale_id,
                "export_url": "https://gamma.app/docs/gen-li-000/pdf",
                "created_at": "2026-02-06T14:00:00+00:00",
            },
            {
                "type": "carousel",
                "platform": "linkedin",
                "generation_id": fresh_id,
                "pdf_path": str(preferred),
                "export_url": "https://gamma.app/docs/gen-li-001/pdf",
                "created_at": "2026-02-06T15:00:00+00:00",
            },
        ]
    )
    service.publish_record(record, platform="linkedin")
    check(
        "pdf_path on the record preferred over stale PNG-zip entry",
        capturing.captured.media_urls == [str(preferred)],
        f"media_urls={capturing.captured.media_urls!r}",
    )


def stage_no_pdf_warns(tmp: Path) -> None:
    print("\nStage 1c: LinkedIn carousel without PDF -> no media, no PNG fallback")
    service = build_service(tmp)
    capturing = CapturingManager()
    ProjectPublishingService.build_manager = lambda self, project_id=None: capturing

    record = linkedin_record(
        [
            {
                "type": "carousel",
                "platform": "linkedin",
                "generation_id": "gen_missing",
                "export_url": "",
                "num_cards": 5,
            }
        ]
    )
    attempt = service.publish_record(record, platform="linkedin")
    check("publish still succeeds without media", attempt.result.success)
    check(
        "media_urls empty (never N loose PNGs)",
        capturing.captured.media_urls == [],
        f"media_urls={capturing.captured.media_urls!r}",
    )


def stage_non_linkedin(tmp: Path) -> None:
    print("\nStage 1d: non-LinkedIn record keeps publishing without media")
    service = build_service(tmp)
    capturing = CapturingManager()
    ProjectPublishingService.build_manager = lambda self, project_id=None: capturing

    record = linkedin_record(
        [{"type": "carousel", "platform": "twitter", "generation_id": "gen_tw_1"}]
    )
    record["post_data"]["platform"] = "twitter"
    record["post_data"]["publish_channel"] = "twitter"
    service.publish_record(record, platform="twitter")
    check(
        "twitter carousel has no media_urls",
        capturing.captured.media_urls == [],
        f"media_urls={capturing.captured.media_urls!r}",
    )


# ---------------------------------------------------------------------------
# Stage 2: TypefullyProvider uploads ONE PDF; file_name key; bare S3 PUT
# ---------------------------------------------------------------------------


def stage_typefully_upload(request: PublishRequest) -> None:
    print("\nStage 2: TypefullyProvider upload + draft (mock HTTP)")
    import integrations.typefully_provider as tp

    recorder = HttpRecorder()
    original_requests = tp.requests
    tp.requests = recorder.stub
    try:
        provider = tp.TypefullyProvider(api_key="dry-run-key")
        result = provider.publish(request)
    finally:
        tp.requests = original_requests

    check("Typefully draft created (mock)", result.success, result.error or "")

    check(
        "exactly ONE media upload request (single PDF, not 5 PNGs)",
        len(recorder.upload_posts) == 1,
        f"upload POSTs={len(recorder.upload_posts)}",
    )
    if recorder.upload_posts:
        upload_kwargs = recorder.upload_posts[0]
        payload = upload_kwargs.get("json") or {}
        check(
            'upload JSON uses "file_name" key',
            "file_name" in payload and "filename" not in payload,
            f"payload keys={sorted(payload)}",
        )
        check(
            "uploaded file is the .pdf document",
            str(payload.get("file_name", "")).endswith(".pdf"),
            f"file_name={payload.get('file_name')!r}",
        )

    check(
        "exactly ONE S3 PUT (one document)",
        len(recorder.s3_puts) == 1,
        f"S3 PUTs={len(recorder.s3_puts)}",
    )
    if recorder.s3_puts:
        put_kwargs = recorder.s3_puts[0]
        headers = put_kwargs.get("headers")
        check(
            "S3 PUT has NO Content-Type header",
            headers is None or "Content-Type" not in headers,
            f"headers={headers!r}",
        )

    check(
        "exactly ONE media status poll per upload",
        len(recorder.status_gets) == 1,
        f"poll GETs={len(recorder.status_gets)}",
    )

    check(
        "exactly ONE draft POST",
        len(recorder.draft_posts) == 1,
        f"draft POSTs={len(recorder.draft_posts)}",
    )
    if recorder.draft_posts:
        payload = recorder.draft_posts[0].get("json") or {}
        posts = payload.get("platforms", {}).get("linkedin", {}).get("posts", [])
        media_ids = posts[0].get("media_ids", []) if posts else []
        check(
            "draft first post carries exactly one media_ids entry",
            len(media_ids) == 1,
            f"media_ids={media_ids!r}",
        )
        check(
            "media_ids references the uploaded PDF media",
            media_ids == ["media_pdf_1"],
            f"media_ids={media_ids!r}",
        )


# ---------------------------------------------------------------------------
# Stage 3: direct _upload_media contract check
# ---------------------------------------------------------------------------


def stage_upload_media_contract(tmp: Path, pdf_path: Path) -> None:
    print("\nStage 3: _upload_media contract (file_name / bare PUT)")
    import integrations.typefully_provider as tp

    recorder = HttpRecorder()
    original_requests = tp.requests
    tp.requests = recorder.stub
    try:
        provider = tp.TypefullyProvider(api_key="dry-run-key")
        media_id = provider._upload_media(42, str(pdf_path))
    finally:
        tp.requests = original_requests

    check("_upload_media returns a media_id", media_id == "media_pdf_1", f"got {media_id!r}")
    if recorder.upload_posts:
        payload = recorder.upload_posts[0].get("json") or {}
        check(
            'upload JSON key is "file_name"',
            payload.get("file_name") == pdf_path.name,
            f"payload={payload!r}",
        )
    if recorder.s3_puts:
        check(
            "S3 PUT sent without Content-Type header",
            "Content-Type" not in (recorder.s3_puts[0].get("headers") or {}),
        )


# ---------------------------------------------------------------------------
# Stage 4: Gamma payload export format
# ---------------------------------------------------------------------------


def stage_gamma_export_format() -> None:
    print("\nStage 4: Gamma generate_carousel exportAs for LinkedIn")

    captured_payloads: List[Dict] = []

    async def fake_submit_and_poll(self, payload, timeout=120):
        captured_payloads.append(payload)
        return {
            "success": True,
            "gamma_url": "u",
            "export_url": "e",
            "generation_id": "g",
            "error": None,
        }

    import integrations.gamma_api as gamma_module

    original = gamma_module.GammaAPIClient._submit_and_poll
    gamma_module.GammaAPIClient._submit_and_poll = fake_submit_and_poll
    try:
        import asyncio

        client = gamma_module.GammaAPIClient(api_key="dry-run-key")

        async def run():
            await client.generate_carousel(content="c", title="t", num_cards=7, platform="linkedin")
            await client.generate_carousel(content="c", title="t", num_cards=5, platform="twitter")
            await client.generate_visual_prop(content="c", title="t", platform="linkedin")

        asyncio.run(run())
    finally:
        gamma_module.GammaAPIClient._submit_and_poll = original

    check(
        "LinkedIn carousel requests exportAs=pdf",
        captured_payloads[0].get("exportAs") == "pdf",
        f"exportAs={captured_payloads[0].get('exportAs')!r}",
    )
    check(
        "non-LinkedIn carousel keeps exportAs=png",
        captured_payloads[1].get("exportAs") == "png",
        f"exportAs={captured_payloads[1].get('exportAs')!r}",
    )
    check(
        "one-punch LinkedIn visual prop stays a single PNG",
        captured_payloads[2].get("exportAs") == "png",
        f"exportAs={captured_payloads[2].get('exportAs')!r}",
    )


def main() -> int:
    print("Dry run: LinkedIn carousel -> Typefully PDF document media")
    print("(all HTTP mocked; no live Typefully calls)")
    with tempfile.TemporaryDirectory(prefix="draper_dry_run_") as tmp_dir:
        tmp = Path(tmp_dir)
        request = stage_publish_record(tmp)
        stage_pdf_path_preference(tmp)
        stage_no_pdf_warns(tmp)
        stage_non_linkedin(tmp)
        stage_typefully_upload(request)
        stage_upload_media_contract(tmp, Path(request.media_urls[0]))
        stage_gamma_export_format()

    print()
    if FAILURES:
        print(f"RESULT: FAIL ({len(FAILURES)} failing checks)")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("RESULT: PASS (all checks passed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
