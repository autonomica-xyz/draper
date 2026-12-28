"""Z.AI Web Reader MCP contract tests for IdeaLabService._fetch_url_content.

All HTTP is mocked via httpx.MockTransport — no network access. Freezes the
MCP streamable-HTTP handshake:

    1. JSON-RPC ``initialize`` → capture ``Mcp-Session-Id`` response header
    2. ``notifications/initialized`` (notification: no id)
    3. ``tools/call`` with tool name ``webReader`` and ``{"url": ...}``

plus the ``Accept: application/json, text/event-stream`` negotiation and
parsing of both plain-JSON and SSE (``data:`` line) response bodies. Failure
paths keep the existing graceful fallback (enrichment records the error).
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Generator, List

import httpx
import pytest

import services.idea_lab as idea_lab_module
from data.sqlite_store import SQLiteStore
from services.idea_lab import IdeaLabService, ZAI_READER_URL

TARGET_URL = "https://example.com/blog/post"
SESSION_ID = "sess-1860a2f7c9"

INIT_RESULT = {
    "protocolVersion": "2025-03-26",
    "capabilities": {"tools": {}},
    "serverInfo": {"name": "web_reader", "version": "1.2.0"},
}


class _Recorder:
    """httpx.MockTransport handler that records every request it serves."""

    def __init__(self, handler):
        self.requests: List[httpx.Request] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


def _payload(request: httpx.Request) -> dict:
    return json.loads(request.content.decode("utf-8"))


def _install_mock_http(monkeypatch, handler) -> _Recorder:
    """Patch idea_lab's httpx.Client to route through a MockTransport."""
    real_client = httpx.Client
    recorder = _Recorder(handler)

    def _factory(**kwargs):
        return real_client(transport=httpx.MockTransport(recorder), **kwargs)

    monkeypatch.setattr(idea_lab_module.httpx, "Client", _factory)
    return recorder


def _default_handler(
    *,
    session_id: str = SESSION_ID,
    call_response: httpx.Response,
):
    """Build a handler serving the standard 3-step MCP handshake."""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _payload(request)
        method = payload.get("method", "")
        if method == "initialize":
            headers = {"Mcp-Session-Id": session_id} if session_id else {}
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": INIT_RESULT}, headers=headers
            )
        if method == "notifications/initialized":
            return httpx.Response(202, text="")
        if method == "tools/call":
            return call_response
        return httpx.Response(400, json={"error": f"unexpected method {method!r}"})

    return handler


def _json_call_response(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"content": [{"type": "text", "text": text}]},
        },
    )


@pytest.fixture
def service() -> Generator[IdeaLabService, None, None]:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = SQLiteStore(data_dir=tmpdir, db_path=Path(tmpdir) / "test.sqlite3", migrate=False)
        yield IdeaLabService(store)


@pytest.fixture(autouse=True)
def _zai_credentials(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.delenv("ZAI_MODEL", raising=False)


class TestMCPHandshake:
    def test_initialize_then_initialized_then_tools_call(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("Hello page body"))
        )

        text = service._fetch_url_content(TARGET_URL)

        assert text == "Hello page body"
        methods = [_payload(r).get("method") for r in recorder.requests]
        assert methods == ["initialize", "notifications/initialized", "tools/call"]

    def test_initialize_payload_shape(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        init = _payload(recorder.requests[0])
        assert init["jsonrpc"] == "2.0"
        assert init["method"] == "initialize"
        assert "id" in init
        params = init["params"]
        assert params["protocolVersion"]
        assert isinstance(params["capabilities"], dict)
        assert params["clientInfo"]["name"]

    def test_initialized_is_a_notification_without_id(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        notification = _payload(recorder.requests[1])
        assert notification == {"jsonrpc": "2.0", "method": "notifications/initialized"}

    def test_tools_call_uses_web_reader_tool_with_url_argument(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        call = _payload(recorder.requests[2])
        assert call["method"] == "tools/call"
        assert call["params"]["name"] == "webReader"
        assert call["params"]["arguments"] == {"url": TARGET_URL}

    def test_all_requests_hit_the_reader_endpoint_with_bearer_auth(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        assert len(recorder.requests) == 3
        for request in recorder.requests:
            assert str(request.url) == ZAI_READER_URL
            assert request.headers["Authorization"] == "Bearer test-key"


class TestSessionIdHandling:
    def test_session_id_sent_on_subsequent_requests_only(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        assert "mcp-session-id" not in recorder.requests[0].headers
        assert recorder.requests[1].headers["Mcp-Session-Id"] == SESSION_ID
        assert recorder.requests[2].headers["Mcp-Session-Id"] == SESSION_ID

    def test_missing_session_id_still_works_without_header(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch,
            _default_handler(session_id="", call_response=_json_call_response("body text")),
        )

        text = service._fetch_url_content(TARGET_URL)

        assert text == "body text"
        for request in recorder.requests:
            assert "mcp-session-id" not in request.headers


class TestAcceptHeader:
    def test_every_request_negotiates_json_and_sse(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("x"))
        )
        service._fetch_url_content(TARGET_URL)

        for request in recorder.requests:
            assert request.headers["Accept"] == "application/json, text/event-stream"


class TestResponseParsing:
    def test_plain_json_response(self, service, monkeypatch):
        _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("Plain JSON body"))
        )
        assert service._fetch_url_content(TARGET_URL) == "Plain JSON body"

    def test_sse_response_with_data_lines(self, service, monkeypatch):
        sse_body = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"SSE fetched body"}]}}\n'
            "\n"
        )
        call_response = httpx.Response(
            200, text=sse_body, headers={"content-type": "text/event-stream"}
        )
        _install_mock_http(monkeypatch, _default_handler(call_response=call_response))

        assert service._fetch_url_content(TARGET_URL) == "SSE fetched body"

    def test_sse_stream_prefers_the_jsonrpc_response_message(self, service, monkeypatch):
        # Server notification first, then the actual response to our request.
        sse_body = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":50}}\n'
            "\n"
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"final text"}]}}\n'
            "\n"
        )
        call_response = httpx.Response(
            200, text=sse_body, headers={"content-type": "text/event-stream"}
        )
        _install_mock_http(monkeypatch, _default_handler(call_response=call_response))

        assert service._fetch_url_content(TARGET_URL) == "final text"

    def test_sse_multiline_data_fields_are_joined(self, service, monkeypatch):
        # Per SSE spec, multi-line data fields are joined with newlines; for a
        # JSON-RPC payload the split must land on JSON whitespace to stay valid.
        inner = json.dumps(
            {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "joined"}]}}
        )
        split_at = inner.index(', "id"')
        sse_body = f"event: message\ndata: {inner[:split_at]},\ndata: {inner[split_at + 1 :]}\n\n"
        call_response = httpx.Response(
            200, text=sse_body, headers={"content-type": "text/event-stream"}
        )
        _install_mock_http(monkeypatch, _default_handler(call_response=call_response))

        assert service._fetch_url_content(TARGET_URL) == "joined"

    def test_jsonrpc_error_response_raises_with_message(self, service, monkeypatch):
        call_response = httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": "tool failed"}},
        )
        _install_mock_http(monkeypatch, _default_handler(call_response=call_response))

        with pytest.raises(ValueError, match="tool failed"):
            service._fetch_url_content(TARGET_URL)

    def test_empty_content_raises(self, service, monkeypatch):
        _install_mock_http(monkeypatch, _default_handler(call_response=_json_call_response("  ")))

        with pytest.raises(ValueError, match="empty content"):
            service._fetch_url_content(TARGET_URL)


class TestFailureFallback:
    def test_missing_api_key_raises_before_any_http(self, service, monkeypatch):
        monkeypatch.delenv("ZAI_API_KEY")

        def _fail(request):
            raise AssertionError("no HTTP request should be made without an API key")

        _install_mock_http(monkeypatch, _fail)

        with pytest.raises(ValueError, match="ZAI_API_KEY not configured"):
            service._fetch_url_content(TARGET_URL)

    def test_http_error_on_initialize_propagates(self, service, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "boom"})

        _install_mock_http(monkeypatch, handler)

        with pytest.raises(httpx.HTTPStatusError):
            service._fetch_url_content(TARGET_URL)

    def test_fetch_failure_degrades_enrichment_gracefully(self, service, monkeypatch):
        """URL fetch failure must keep the existing fallback: enrichment records
        the error instead of crashing the pipeline."""

        def handler(request: httpx.Request) -> httpx.Response:
            payload = _payload(request)
            if payload.get("method") == "initialize":
                return httpx.Response(503, json={"error": "overloaded"})
            return httpx.Response(200, json={})

        _install_mock_http(monkeypatch, handler)

        material = service.add_source_material(project_id="proj-1", url=TARGET_URL)
        result = service.enrich_source_material(material["material_id"])

        meta = result["metadata_json"]
        assert meta["enrichment_status"] in ("partial", "failed")
        assert "URL fetch failed" in meta.get("enrichment_error", "")

    def test_successful_fetch_feeds_enrichment(self, service, monkeypatch):
        recorder = _install_mock_http(
            monkeypatch, _default_handler(call_response=_json_call_response("Fetched page body"))
        )

        class _FakeResponse:
            def __init__(self, content):
                self.choices = [
                    type("Choice", (), {"message": type("Msg", (), {"content": content})()})()
                ]

        import unittest.mock

        with unittest.mock.patch(
            "services.idea_lab.litellm.completion",
            side_effect=lambda **kw: _FakeResponse(
                '["point-1"]' if "key points" in kw["messages"][0]["content"] else '["tag-1"]'
            ),
        ):
            material = service.add_source_material(project_id="proj-1", url=TARGET_URL)
            result = service.enrich_source_material(material["material_id"])

        meta = result["metadata_json"]
        assert meta["enrichment_status"] == "enriched"
        assert meta["fetched_content_length"] == len("Fetched page body")
        assert meta["key_points"] == ["point-1"]
        assert meta["auto_tags"] == ["tag-1"]
        # The webReader tool call carried the target URL
        call = _payload(recorder.requests[2])
        assert call["params"]["name"] == "webReader"
        assert call["params"]["arguments"]["url"] == TARGET_URL
