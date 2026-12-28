"""Twitter/X should attach a visual_prop PNG when present."""

from pathlib import Path

from integrations.publishing_provider import PublishRequest, PublishResult
from services import media_resolution
from services.publishing_service import ProjectPublishingService


class _CapturingManager:
    def __init__(self):
        self.captured = None

    def publish(self, request: PublishRequest, provider_name=None) -> PublishResult:
        self.captured = request
        return PublishResult(
            success=True, draft_id="d1", provider=provider_name or "typefully"
        )


class _StubProjectManager:
    """Minimal stand-in so ProjectPublishingService can construct."""

    store = None


class _StubContext:
    def require_record_project_id(self, record):
        return record.get("project_id") or "p1"

    def get_provider_for_platform(self, project_id, platform):
        return "typefully"

    def infer_provider_for_platform(self, project_id, platform):
        return "typefully"

    def find_enabled_account_id(self, project_id, platform, provider):
        return f"typefully_1_{platform}"


def _service(tmp_path: Path, capturing: _CapturingManager) -> ProjectPublishingService:
    svc = ProjectPublishingService(
        project_manager=_StubProjectManager(),
        data_dir=tmp_path,
        project_context=_StubContext(),
    )
    svc.build_manager = lambda project_id=None: capturing
    return svc


def test_resolve_twitter_image_from_visual_prop(tmp_path: Path):
    png = tmp_path / "punch.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    record = {
        "review_id": "r1",
        "media": {"visual_prop": {"type": "visual_prop", "image_path": str(png)}},
        "post_data": {"platform": "twitter", "content": "hello"},
    }
    assert media_resolution.resolve_twitter_image(record, tmp_path) == str(png)


def test_publish_attaches_twitter_image(tmp_path: Path):
    png = tmp_path / "punch.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    capturing = _CapturingManager()
    service = _service(tmp_path, capturing)
    record = {
        "review_id": "r1",
        "project_id": "p1",
        "media": {"visual_prop": {"type": "visual_prop", "image_path": str(png)}},
        "post_data": {"platform": "twitter", "content": "hello", "project_id": "p1"},
    }
    attempt = service.publish_record(record, platform="twitter")
    assert attempt.result.success
    assert capturing.captured is not None
    assert capturing.captured.media_urls == [str(png)]


def test_publish_without_media_returns_empty(tmp_path: Path, capsys):
    capturing = _CapturingManager()
    service = _service(tmp_path, capturing)
    record = {
        "review_id": "r2",
        "project_id": "p1",
        "media": {},
        "post_data": {"platform": "twitter", "content": "text only", "project_id": "p1"},
    }
    attempt = service.publish_record(record, platform="twitter")
    assert attempt.result.success
    assert capturing.captured.media_urls == []
    assert "WITHOUT media" in capsys.readouterr().out
