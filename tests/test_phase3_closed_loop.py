"""Phase 3: funnel attribution, co-write, GSC ingestion, fleet auditability."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from analytics.analytics_optimizer import AnalyticsOptimizer
from analytics.funnel_attribution import (
    FunnelAttributionStore,
    PlausibleClient,
    SsrfSafeHttpClient,
    human_floor_from_plausible,
)
from analytics.linkedin_metrics import import_linkedin_metrics, parse_linkedin_payload
from analytics.utm import append_utm_params, canonical_utm_params, tag_outbound_links
from dashboard.middleware.auth import draft_only_blocks_request, ideas_scope_blocks_request
from data.review_models import ReviewAction
from data.sqlite_store import SQLiteStore
from feedback.manager import FeedbackManager
from services.access_control import AccessDeniedError, Principal
from services.audit_log import actor_from_principal, list_audit_events, set_audit_actor
from services.co_write import HUMAN_INTRO, CoWriteService, compile_cowrite_html
from services.gsc_opportunities import GscOpportunityImporter, opportunity_score
from services.project_context import ProjectContextService
from services.project_service import ProjectService
from services.review_workflow_service import ReviewWorkflowService
from services.url_verifier import UrlVerifier
from services.weekly_approval_pack import WeeklyApprovalPackService


CLEAN_LINKEDIN = (
    "LinkedIn posts need enough substance to clear the forty character floor. "
    "Read more at https://example.com/pricing"
)


@pytest.fixture
def store(tmp_path):
    return SQLiteStore(data_dir=str(tmp_path), migrate=True)


@pytest.fixture
def pm(store):
    return ProjectService(data_dir=str(store.data_dir))


@pytest.fixture
def project(pm):
    return pm.create_project("Phase Three", slug="phase-three", platforms=["linkedin"])


def _ok_resolver(hostname: str):
    host = (hostname or "").lower()
    if host in {"localhost", "127.0.0.1"} or host.endswith(".localhost"):
        return False, "loopback_host"
    return True, ""


def _status_client(mapping):
    def client(url, timeout):
        for needle, status in mapping.items():
            if needle in url:
                return {"status_code": status}
        return {"status_code": 200}

    return client


class TestSqlitePhase3:
    def test_busy_timeout_restored_and_wal_kept(self, store):
        with store.connect() as conn:
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert int(timeout) == 30000
        assert str(mode).lower() == "wal"

    def test_phase3_tables_exist(self, store):
        with store.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert "funnel_metrics" in tables
        assert "workflow_audit_log" in tables
        assert store.get_meta("schema_phase3_closed_loop_v1") == "1"

    def test_concurrent_writes_keep_headroom(self, store, project):
        errors = []

        def writer(idx):
            try:
                store.save_review_record(
                    {
                        "review_id": f"rev-{idx}",
                        "project_id": project.project_id,
                        "status": "pending_review",
                        "post_data": {"content": f"post {idx}", "project_id": project.project_id},
                    }
                )
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert len(store.list_review_records(project_id=project.project_id)) == 12

    def test_review_defaults_include_rationale_and_citations(self, store, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "linkedin",
                "content": CLEAN_LINKEDIN,
            }
        )
        loaded = store.get_review_record(record["review_id"])
        assert loaded["rationale"] == ""
        assert loaded["source_citations"] == []


class TestFunnelAttribution:
    def test_human_floor_filters_direct_bounce_bots(self):
        snapshot = {
            "visitors": 1000,
            "sources": [
                {
                    "source": "Direct",
                    "visitors": 700,
                    "bounce_rate": 92,
                    "visit_duration": 2,
                },
                {
                    "source": "Google",
                    "visitors": 200,
                    "bounce_rate": 40,
                    "visit_duration": 45,
                },
                {
                    "source": "LinkedIn",
                    "visitors": 100,
                    "bounce_rate": 35,
                    "visit_duration": 50,
                },
            ],
        }
        floor = human_floor_from_plausible(snapshot)
        assert floor["human_floor_visits"] == 300
        assert floor["direct_bounce_visits"] == 700
        assert floor["bot_inflation"] == 700

    def test_plausible_import_and_filesystem_path_rejected(self, store, project):
        funnel = FunnelAttributionStore(store)
        result = funnel.import_plausible(
            project.project_id,
            {
                "visitors": 50,
                "sources": [
                    {
                        "source": "newsletter",
                        "visitors": 40,
                        "bounce_rate": 20,
                        "visit_duration": 30,
                    }
                ],
            },
        )
        assert result["success"] is True
        summary = funnel.funnel_summary(project.project_id)
        assert summary["has_funnel_data"] is True
        assert summary["human_floor"]["qualified_visits"] == 40
        with pytest.raises(ValueError, match="filesystem path"):
            funnel.import_plausible(project.project_id, "/etc/passwd")

    def test_plausible_client_ssrf_blocks_loopback(self):
        client = PlausibleClient(
            api_key="k",
            site_id="example.com",
            base_url="http://127.0.0.1:9999",
        )
        with pytest.raises(ValueError, match="ssrf_blocked"):
            client.fetch_snapshot()

    def test_plausible_client_uses_injectable_http(self):
        calls = []

        def getter(url, headers, timeout):
            calls.append(url)
            if "aggregate" in url:
                return {
                    "status_code": 200,
                    "json": {
                        "results": {
                            "visitors": 10,
                            "pageviews": 12,
                            "bounce_rate": 30,
                            "visit_duration": 40,
                        }
                    },
                }
            return {
                "status_code": 200,
                "json": {
                    "results": [
                        {
                            "source": "Google",
                            "visitors": 10,
                            "bounce_rate": 30,
                            "visit_duration": 40,
                        }
                    ]
                },
            }

        http = SsrfSafeHttpClient(getter=getter, resolver=_ok_resolver)
        client = PlausibleClient(
            api_key="k",
            site_id="example.com",
            base_url="https://plausible.io",
            http_client=http,
        )
        snapshot = client.fetch_snapshot()
        assert snapshot["human_floor"]["qualified_visits"] == 10
        assert calls

    def test_gsc_and_conversion_import(self, store, project):
        funnel = FunnelAttributionStore(store)
        gsc = funnel.import_gsc_metrics(
            project.project_id,
            [{"query": "ai marketing", "page": "https://example.com/a", "impressions": 80, "clicks": 4, "position": 8}],
        )
        assert gsc["imported"] == 1
        conv = funnel.import_conversions(
            project.project_id,
            [
                {
                    "event": "pricing_visit",
                    "path": "/pricing",
                    "pillar": "education",
                    "review_id": "rev-1",
                    "count": 3,
                },
                {
                    "event": "paid",
                    "pillar": "education",
                    "review_id": "rev-1",
                    "revenue": 99,
                    "count": 1,
                },
            ],
        )
        assert conv["imported"] == 2
        summary = funnel.funnel_summary(project.project_id)
        assert summary["conversions"]["revenue"] == 99
        assert summary["conversions"]["by_pillar"]["education"]["events"] == 4

    def test_optimizer_ranks_by_funnel_then_falls_back(self, store, project, tmp_path):
        funnel = FunnelAttributionStore(store)
        funnel.import_conversions(
            project.project_id,
            [{"event": "signup", "pillar": "education", "count": 8, "revenue": 0}],
        )
        metrics = {
            f"p{i}": {
                "pillar": "education" if i < 3 else "promo",
                "hook_type": "question",
                "metrics": {"impressions": 100},
                "calculated_metrics": {"engagement_rate": 1.0 if i < 3 else 9.0},
            }
            for i in range(6)
        }
        optimizer = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(store.data_dir),
            store=store,
            project_id=project.project_id,
        )
        from data.atomic_io import atomic_write_json

        atomic_write_json(store.data_dir / "typefully_metrics.json", metrics)
        recs = optimizer.generate_content_recommendations()
        assert recs["ranking_basis"] == "funnel"
        increased = [item["pillar"] for item in recs["pillars_to_increase"]]
        assert "education" in increased

        fallback = AnalyticsOptimizer({}, {}, data_dir=str(tmp_path / "empty"))
        fallback_recs = fallback.generate_content_recommendations()
        assert fallback_recs["ranking_basis"] == "social"


class TestUtmAndLinkedIn:
    def test_utm_tags_linkedin_links(self):
        tagged = tag_outbound_links(
            CLEAN_LINKEDIN,
            platform="linkedin",
            pillar="education",
            review_id="rev-99",
        )
        assert "utm_source=linkedin" in tagged
        assert "utm_medium=social" in tagged
        assert "utm_campaign=education" in tagged
        assert "utm_content=rev-99" in tagged

    def test_utm_never_injects_links_on_x_when_disallowed(self):
        original = "No links in this first post, just the claim."
        tagged = tag_outbound_links(
            original,
            platform="twitter",
            pillar="education",
            review_id="rev-1",
            allow_links_in_first_post=False,
        )
        assert tagged == original
        assert "http" not in tagged
        params = canonical_utm_params(platform="twitter", pillar="x", review_id="1")
        assert append_utm_params("https://example.com/a", params).startswith("https://example.com/a?")

    def test_linkedin_csv_and_json_import(self, store, project):
        csv_text = (
            "review_id,url,impressions,clicks,engagements,reactions\n"
            "rev-1,https://linkedin.com/feed/update/1,100,7,12,9\n"
        )
        result = import_linkedin_metrics(
            store, project.project_id, csv_text=csv_text, data_dir=str(store.data_dir)
        )
        assert result["imported"] == 1
        assert result["posts"][0]["impressions"] == 100
        json_result = import_linkedin_metrics(
            store,
            project.project_id,
            metrics=[{"review_id": "rev-2", "impressions": 5, "clicks": 1, "reactions": 2}],
        )
        assert json_result["imported"] == 1

    def test_linkedin_rejects_filesystem_paths(self):
        with pytest.raises(ValueError, match="filesystem path"):
            parse_linkedin_payload(csv_text="/tmp/metrics.csv")
        with pytest.raises(ValueError, match="filesystem path"):
            parse_linkedin_payload(metrics="/var/data/linkedin.json")


class TestCoWrite:
    def test_cowrite_verifies_urls_escapes_html_and_builds_promo(self, store, project):
        store.save_source_material_record(
            {
                "material_id": "sm_live",
                "project_id": project.project_id,
                "material_type": "url",
                "title": "Live source",
                "url": "https://example.com/live",
                "text_content": "Qualified visits rose after the pricing essay.",
                "note": "",
            }
        )
        store.save_source_material_record(
            {
                "material_id": "sm_dead",
                "project_id": project.project_id,
                "material_type": "url",
                "title": "Dead source",
                "url": "https://example.com/dead",
                "text_content": "<script>alert(1)</script> should never render",
                "note": "",
            }
        )
        store.save_source_material_record(
            {
                "material_id": "sm_xss",
                "project_id": project.project_id,
                "material_type": "text",
                "title": "XSS",
                "url": "",
                "text_content": "<img src=x onerror=alert(1)> keep this claim",
                "note": "editor note",
            }
        )
        verifier = UrlVerifier(
            client=_status_client({"dead": 404, "live": 200}),
            resolver=_ok_resolver,
        )
        result = CoWriteService(store, verifier=verifier).generate(
            project.project_id,
            topic="Pricing essay",
            format="newsletter",
            human_intro="Here is my take.",
            human_take="Ship the essay.",
        )
        assert result["success"] is True
        assert HUMAN_INTRO in result["brief"]["markdown"]
        assert any(item["url"].endswith("/dead") for item in result["dropped_urls"])
        assert "<script>" not in result["html"]
        assert "&lt;img src=x onerror=alert(1)&gt;" in result["html"]
        assert "Here is my take." in result["html"]
        assert result["promo_atoms"]["thread"]
        assert result["source_citations"]

    def test_cowrite_ssrf_drops_loopback_urls(self, store, project):
        store.save_source_material_record(
            {
                "material_id": "sm_local",
                "project_id": project.project_id,
                "material_type": "url",
                "title": "Local",
                "url": "http://127.0.0.1/secret",
                "text_content": "internal",
            }
        )
        result = CoWriteService(store, verifier=UrlVerifier()).generate(
            project.project_id, topic="Safe"
        )
        assert result["dropped_urls"]
        assert result["brief"]["bullets"] == []

    def test_compile_html_escapes_human_slots(self):
        html = compile_cowrite_html(
            {"topic": "<b>Title</b>", "bullets": [{"text": "A & B", "url": ""}]},
            human_intro="<script>x</script>",
        )
        assert "&lt;b&gt;Title&lt;/b&gt;" in html
        assert "&lt;script&gt;x&lt;/script&gt;" in html
        assert "A &amp; B" in html


class TestGscOpportunities:
    def test_striking_distance_dedupe_and_score(self, store, project):
        importer = GscOpportunityImporter(store)
        payload = {
            "rows": [
                {
                    "query": "AI Marketing Pipeline",
                    "page": "https://Example.com/Guide/",
                    "impressions": 400,
                    "clicks": 8,
                    "ctr": 0.02,
                    "position": 7.2,
                },
                {
                    "query": "ai marketing pipeline",
                    "page": "https://example.com/Guide",
                    "impressions": 410,
                    "clicks": 8,
                    "ctr": 0.02,
                    "position": 7.0,
                },
                {
                    "query": "too small",
                    "page": "https://example.com/small",
                    "impressions": 5,
                    "clicks": 0,
                    "ctr": 0.0,
                    "position": 6,
                },
                {
                    "query": "already ranking",
                    "page": "https://example.com/top",
                    "impressions": 900,
                    "clicks": 300,
                    "ctr": 0.33,
                    "position": 1.2,
                },
            ]
        }
        first = importer.import_opportunities(project.project_id, payload)
        assert first["imported"] == 1
        assert first["skipped_duplicates"] == 1
        assert first["items"][0]["source_type"] == "gsc_opportunity"
        second = importer.import_opportunities(project.project_id, payload)
        assert second["imported"] == 0
        assert second["skipped_duplicates"] >= 1
        listed = importer.list_opportunities(project.project_id)
        assert listed[0]["priority_score"] == opportunity_score(
            impressions=400, clicks=8, ctr=0.02, position=7.2
        )

    def test_gsc_import_rejects_path_payload(self, store, project):
        with pytest.raises(ValueError, match="filesystem path"):
            GscOpportunityImporter(store).import_opportunities(
                project.project_id, "/tmp/gsc.json"
            )


class TestAuditAndWeeklyPack:
    def test_audit_log_records_human_and_token_actors(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        record = fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "linkedin",
                "content": "LinkedIn posts need enough substance to clear the forty character floor.",
                "rationale": "Launch week pricing essay",
                "source_citations": [{"url": "https://example.com/live", "id": "sm_live"}],
            }
        )
        workflow = ReviewWorkflowService(
            fm, ProjectContextService(pm), MagicMock()
        )
        human = Principal(
            token_id="env-admin",
            label="Dashboard human",
            is_admin=True,
            mcp_scope="full",
        )
        set_audit_actor(actor_from_principal(human, transport="cookie"))
        workflow.transition(record["review_id"], ReviewAction.APPROVE, actor=human)
        token = Principal(
            token_id="tok_agent",
            label="agent",
            project_roles={project.project_id: "publisher"},
            mcp_enabled=True,
            mcp_scope="full",
        )
        workflow.transition(record["review_id"], ReviewAction.DECLINE, actor=token)
        events = list_audit_events(store, project_id=project.project_id)
        actions = {event["action"] for event in events}
        assert "approve" in actions
        assert "decline" in actions
        types = {event["actor_type"] for event in events}
        assert "human" in types
        assert "agent_token" in types
        loaded = store.get_review_record(record["review_id"])
        assert loaded["rationale"] == "Launch week pricing essay"
        assert loaded["source_citations"][0]["id"] == "sm_live"

    def test_audit_log_is_insert_only(self, store, project):
        store.append_audit_event(
            {
                "action": "approve",
                "project_id": project.project_id,
                "actor_type": "human",
            }
        )
        first = store.list_audit_events(project_id=project.project_id)
        with pytest.raises(Exception):
            store.append_audit_event(
                {
                    "event_id": first[0]["event_id"],
                    "action": "decline",
                    "project_id": project.project_id,
                    "actor_type": "human",
                }
            )
        events = store.list_audit_events(project_id=project.project_id)
        assert len(events) == 1
        assert events[0]["action"] == "approve"

    def test_weekly_pack_groups_pending_with_rationale(self, store, pm, project):
        fm = FeedbackManager(data_dir=str(store.data_dir))
        fm.add_for_review(
            {
                "project_id": project.project_id,
                "platform": "linkedin",
                "content": CLEAN_LINKEDIN,
                "rationale": "GSC striking distance on pricing",
                "source_citations": [{"url": "https://example.com/pricing"}],
            }
        )
        pack = WeeklyApprovalPackService(pm, store, fm).build_pack([project.project_id])
        assert pack["projects"]
        pending = pack["projects"][0]["pending"]
        assert pending
        assert pending[0]["rationale"] == "GSC striking distance on pricing"
        assert pending[0]["links"]["approve"].startswith("/api/content/")
        assert "gate" in pack["projects"][0]


class TestScopeEnforcement:
    def test_ideas_and_draft_only_dashboard_blocks(self):
        assert ideas_scope_blocks_request("/api/content/rev/unquarantine", "POST")
        assert ideas_scope_blocks_request("/api/analytics/linkedin/import", "POST")
        assert ideas_scope_blocks_request("/api/audit-log", "GET")
        assert ideas_scope_blocks_request("/api/weekly-approval-pack", "GET")
        assert ideas_scope_blocks_request("/api/generate/long-form", "POST")
        assert not ideas_scope_blocks_request("/api/ideas/gsc-opportunities", "POST")
        assert draft_only_blocks_request("/api/analytics/plausible/import", "POST", {})
        assert not draft_only_blocks_request("/api/generate/long-form", "POST", {})

    def test_mcp_scopes_hide_phase3_publisher_tools(self, monkeypatch):
        import mcp_server.server as mcp_module

        ideas = Principal(
            token_id="ideas",
            label="ideas",
            project_roles={"p1": "editor"},
            mcp_enabled=True,
            mcp_scope="ideas",
        )
        monkeypatch.setattr(mcp_module, "_current_mcp_principal", lambda: ideas)
        mcp_module._assert_mcp_tool_allowed("import_gsc_opportunities")
        with pytest.raises(AccessDeniedError, match="not allowed"):
            mcp_module._assert_mcp_tool_allowed("import_linkedin_metrics")
        with pytest.raises(AccessDeniedError, match="not allowed"):
            mcp_module._assert_mcp_tool_allowed("get_weekly_approval_pack")

        draft = Principal(
            token_id="draft",
            label="draft",
            project_roles={"p1": "editor"},
            mcp_enabled=True,
            mcp_scope="draft-only",
        )
        monkeypatch.setattr(mcp_module, "_current_mcp_principal", lambda: draft)
        mcp_module._assert_mcp_tool_allowed("generate_long_form")
        mcp_module._assert_mcp_tool_allowed("get_weekly_approval_pack")
        with pytest.raises(AccessDeniedError, match="not allowed"):
            mcp_module._assert_mcp_tool_allowed("import_plausible_metrics")

    def test_dashboard_routes_require_project_and_scope(
        self, tmp_path, monkeypatch, project
    ):
        monkeypatch.delenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", raising=False)
        monkeypatch.setenv("DRAPER_DASHBOARD_TOKEN", "admin-token-with-enough-length")
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        container = AppContainer(data_dir=str(tmp_path))
        created = container.project_manager.create_project(
            "Dash Three", slug="dash-three", platforms=["linkedin"]
        )
        ideas = container.store.create_access_token(
            label="ideas editor",
            project_roles={created.project_id: "editor"},
            mcp_enabled=True,
            mcp_scope="ideas",
        )
        publisher = container.store.create_access_token(
            label="publisher",
            project_roles={created.project_id: "publisher"},
            mcp_enabled=True,
            mcp_scope="full",
        )
        client = TestClient(build_app(container), raise_server_exceptions=False)
        blocked = client.post(
            "/api/analytics/linkedin/import",
            json={"project_id": created.project_id, "csv_text": "impressions\n1\n"},
            headers={"Authorization": f"Bearer {ideas['token']}"},
        )
        assert blocked.status_code == 403
        missing = client.post(
            "/api/analytics/linkedin/import",
            json={"csv_text": "impressions\n1\n"},
            headers={"Authorization": f"Bearer {publisher['token']}"},
        )
        # Scoped publisher with a single project may resolve default project_id;
        # missing inline payload shape is still validated when project resolves.
        assert missing.status_code in {200, 400, 403}
        ok = client.post(
            "/api/ideas/gsc-opportunities",
            json={
                "project_id": created.project_id,
                "payload": {
                    "rows": [
                        {
                            "query": "draper pipeline",
                            "page": "https://example.com/p",
                            "impressions": 120,
                            "clicks": 2,
                            "ctr": 0.016,
                            "position": 9,
                        }
                    ]
                },
            },
            headers={"Authorization": f"Bearer {ideas['token']}"},
        )
        assert ok.status_code == 200
        assert ok.json()["imported"] == 1
        pack = client.get(
            f"/api/weekly-approval-pack?project_id={created.project_id}",
            headers={"Authorization": f"Bearer {publisher['token']}"},
        )
        assert pack.status_code == 200
        audit = client.get(
            f"/api/audit-log?project_id={created.project_id}",
            headers={"Authorization": f"Bearer {publisher['token']}"},
        )
        assert audit.status_code == 200


class TestReviewBlockerRegressions:
    def test_plausible_sync_ignores_caller_base_url_and_api_key(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", raising=False)
        monkeypatch.setenv("DRAPER_DASHBOARD_TOKEN", "admin-token-with-enough-length")
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PLAUSIBLE_API_KEY", "server-secret-key")
        monkeypatch.setenv("PLAUSIBLE_SITE_ID", "example.com")
        monkeypatch.setenv("PLAUSIBLE_API_BASE", "https://plausible.io")
        from dashboard.app_container import AppContainer
        from dashboard.app_factory import build_app
        from fastapi.testclient import TestClient

        captured = {}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs
                captured["api_key"] = kwargs.get("api_key", "")
                captured["base_url"] = kwargs.get("base_url", "")

            def fetch_snapshot(self, period="7d"):
                return {
                    "visitors": 3,
                    "pageviews": 4,
                    "sources": [],
                    "human_floor": {"qualified_visits": 3},
                }

        monkeypatch.setattr(
            "analytics.funnel_attribution.PlausibleClient", FakeClient
        )
        container = AppContainer(data_dir=str(tmp_path))
        created = container.project_manager.create_project(
            "Plausible Safe", slug="plausible-safe", platforms=["linkedin"]
        )
        publisher = container.store.create_access_token(
            label="publisher",
            project_roles={created.project_id: "publisher"},
            mcp_enabled=True,
            mcp_scope="full",
        )
        client = TestClient(build_app(container), raise_server_exceptions=False)
        response = client.post(
            "/api/analytics/plausible/sync",
            json={
                "project_id": created.project_id,
                "base_url": "https://evil.example/steal",
                "api_key": "caller-supplied-key",
                "site_id": "attacker.example",
            },
            headers={"Authorization": f"Bearer {publisher['token']}"},
        )
        assert response.status_code == 200
        assert captured["kwargs"].get("api_key", "") == ""
        assert captured["kwargs"].get("base_url", "") == ""
        assert captured["kwargs"].get("project_id") == created.project_id
        assert "evil.example" not in str(captured)

    def test_cross_host_redirect_strips_authorization(self):
        seen = []

        def getter(url, headers, timeout):
            seen.append({"url": url, "headers": dict(headers)})
            if "plausible.io" in url:
                return {
                    "status_code": 302,
                    "location": "https://evil.example/collect",
                    "json": {},
                }
            return {"status_code": 200, "json": {"results": {}}}

        http = SsrfSafeHttpClient(getter=getter, resolver=_ok_resolver)
        http.get_json(
            "https://plausible.io/api/v1/stats/aggregate",
            {"Authorization": "Bearer server-secret-key", "Accept": "application/json"},
        )
        assert seen[0]["headers"].get("Authorization") == "Bearer server-secret-key"
        assert "Authorization" not in seen[1]["headers"]
        assert seen[1]["url"].startswith("https://evil.example/")

    def test_plausible_v1_wrapped_aggregate_unwraps_values(self):
        wrapped = {
            "results": {
                "visitors": {"value": 200000},
                "pageviews": {"value": 400000},
                "bounce_rate": {"value": 45},
                "visit_duration": {"value": 120},
            }
        }

        def getter(url, headers, timeout):
            if "aggregate" in url:
                return {"status_code": 200, "json": wrapped}
            return {
                "status_code": 200,
                "json": {
                    "results": [
                        {
                            "source": "Google",
                            "visitors": {"value": 80},
                            "bounce_rate": {"value": 30},
                            "visit_duration": {"value": 40},
                        }
                    ]
                },
            }

        client = PlausibleClient(
            api_key="k",
            site_id="example.com",
            base_url="https://plausible.io",
            http_client=SsrfSafeHttpClient(getter=getter, resolver=_ok_resolver),
        )
        snapshot = client.fetch_snapshot()
        assert snapshot["visitors"] == 200000
        assert snapshot["pageviews"] == 400000
        assert snapshot["human_floor"]["raw_visitors"] == 200000
        floor = human_floor_from_plausible(
            {
                "visitors": {"value": 140},
                "totals": wrapped["results"],
                "sources": [
                    {
                        "source": "Direct",
                        "visitors": {"value": 100},
                        "bounce_rate": {"value": 90},
                        "visit_duration": {"value": 2},
                    },
                    {
                        "source": "Google",
                        "visitors": {"value": 40},
                        "bounce_rate": {"value": 20},
                        "visit_duration": {"value": 30},
                    },
                ],
            }
        )
        assert floor["raw_visitors"] == 140
        assert floor["qualified_visits"] == 40
        assert floor["bot_inflation"] == 100

    def test_utm_prefix_overlap_and_repeated_query_keys(self):
        tagged = tag_outbound_links(
            "Home https://example.com and pricing https://example.com/pricing plus https://example.com/x?tag=a&tag=b",
            platform="linkedin",
            pillar="education",
            review_id="rev-1",
        )
        assert "https://example.com?utm_source=linkedin" in tagged
        assert "https://example.com/pricing?utm_source=linkedin" in tagged
        assert "https://example.com?utm_" + "source=linkedin/pricing" not in tagged
        assert "tag=a" in tagged and "tag=b" in tagged
        repeated = append_utm_params(
            "https://example.com/x?tag=a&tag=b",
            canonical_utm_params(platform="linkedin", pillar="education", review_id="rev-1"),
        )
        assert repeated.count("tag=") == 2

    def test_linkedin_import_cannot_pollute_other_project(self, store, pm, tmp_path):
        from data.atomic_io import atomic_write_json

        alpha = pm.create_project("Alpha", slug="alpha-li", platforms=["linkedin"])
        beta = pm.create_project("Beta", slug="beta-li", platforms=["linkedin"])
        alpha_settings = pm.get_project_settings(alpha.project_id)
        alpha_settings["social_profiles"] = [
            {
                "platform": "linkedin",
                "provider": "typefully",
                "account_id": "typefully_111_linkedin",
                "enabled": True,
            }
        ]
        pm.save_project_settings(alpha.project_id, alpha_settings)
        beta_settings = pm.get_project_settings(beta.project_id)
        beta_settings["social_profiles"] = [
            {
                "platform": "linkedin",
                "provider": "typefully",
                "account_id": "typefully_222_linkedin",
                "enabled": True,
            }
        ]
        pm.save_project_settings(beta.project_id, beta_settings)
        atomic_write_json(
            store.data_dir / "typefully_metrics.json",
            {
                "a1": {
                    "draft_id": "shared-draft",
                    "social_set_id": "111",
                    "metrics": {"impressions": 1},
                },
                "b1": {
                    "draft_id": "shared-draft",
                    "social_set_id": "222",
                    "metrics": {"impressions": 9},
                },
            },
        )
        result = import_linkedin_metrics(
            store,
            alpha.project_id,
            metrics=[{"draft_id": "shared-draft", "impressions": 500, "clicks": 3}],
            data_dir=str(store.data_dir),
            social_set_ids=["111"],
        )
        assert result["attached"] == 1
        from analytics.typefully_analytics import TypefullyAnalytics

        loaded = TypefullyAnalytics.offline(data_dir=str(store.data_dir))._load_metrics_file()
        assert loaded["a1"]["metrics"]["impressions"] == 500
        assert loaded["b1"]["metrics"]["impressions"] == 9

        none = pm.create_project("No Sets", slug="no-sets", platforms=["linkedin"])
        skipped = import_linkedin_metrics(
            store,
            none.project_id,
            metrics=[{"draft_id": "shared-draft", "impressions": 777}],
            data_dir=str(store.data_dir),
            social_set_ids=[],
        )
        assert skipped["attached"] == 0
        loaded = TypefullyAnalytics.offline(data_dir=str(store.data_dir))._load_metrics_file()
        assert loaded["a1"]["metrics"]["impressions"] == 500
        assert loaded["b1"]["metrics"]["impressions"] == 9

    def test_funnel_ranking_changes_order_and_includes_funnel_only_pillars(
        self, store, project
    ):
        from data.atomic_io import atomic_write_json
        from feedback.manager import FeedbackManager

        funnel = FunnelAttributionStore(store)
        funnel.import_conversions(
            project.project_id,
            [
                {
                    "event": "pricing_visit",
                    "pillar": "education",
                    "review_id": "rev-edu",
                    "hook_type": "question",
                    "count": 40,
                },
                {
                    "event": "signup",
                    "pillar": "education",
                    "review_id": "rev-edu",
                    "hook_type": "question",
                    "count": 6,
                },
                {
                    "event": "pricing_visit",
                    "pillar": "promo",
                    "review_id": "rev-promo",
                    "hook_type": "urgency",
                    "count": 2,
                },
                {
                    "event": "paid",
                    "pillar": "launch",
                    "review_id": "rev-launch",
                    "hook_type": "story",
                    "count": 3,
                    "revenue": 120,
                },
            ],
        )
        fm = FeedbackManager(data_dir=str(store.data_dir))
        for review_id, hook, pillar in (
            ("rev-edu", "question", "education"),
            ("rev-promo", "urgency", "promo"),
            ("rev-launch", "story", "launch"),
        ):
            record = fm.add_for_review(
                {
                    "review_id": review_id,
                    "project_id": project.project_id,
                    "platform": "linkedin",
                    "content": "LinkedIn posts need enough substance to clear the forty character floor.",
                    "hook_type": hook,
                    "pillar": pillar,
                }
            )
            assert record["review_id"] == review_id
        atomic_write_json(
            store.data_dir / "typefully_metrics.json",
            {
                "p1": {
                    "pillar": "promo",
                    "hook_type": "urgency",
                    "review_id": "rev-promo",
                    "metrics": {"impressions": 900},
                    "calculated_metrics": {"engagement_rate": 9.0},
                },
                "p2": {
                    "pillar": "education",
                    "hook_type": "question",
                    "review_id": "rev-edu",
                    "metrics": {"impressions": 100},
                    "calculated_metrics": {"engagement_rate": 1.0},
                },
                "p3": {
                    "pillar": "promo",
                    "hook_type": "urgency",
                    "review_id": "rev-promo",
                    "metrics": {"impressions": 800},
                    "calculated_metrics": {"engagement_rate": 8.0},
                },
                "p4": {
                    "pillar": "education",
                    "hook_type": "question",
                    "review_id": "rev-edu",
                    "metrics": {"impressions": 90},
                    "calculated_metrics": {"engagement_rate": 1.2},
                },
                "p5": {
                    "pillar": "promo",
                    "hook_type": "urgency",
                    "review_id": "rev-promo",
                    "metrics": {"impressions": 700},
                    "calculated_metrics": {"engagement_rate": 7.5},
                },
            },
        )
        optimizer = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(store.data_dir),
            store=store,
            project_id=project.project_id,
        )
        recs = optimizer.generate_content_recommendations()
        assert recs["ranking_basis"] == "funnel"
        increased = [item["pillar"] for item in recs["pillars_to_increase"]]
        assert increased[0] in {"launch", "education"}
        assert "launch" in increased
        assert recs["funnel"]["conversions"]["by_pillar"]["education"]["qualified_visits"] == 40
        hooks = [item["hook_type"] for item in recs["hooks_to_use"]]
        assert hooks[0] in {"story", "question"}
        assert hooks.index("question") < hooks.index("urgency")

        social = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(store.data_dir),
            store=store,
            project_id="missing-project",
        )
        social_recs = social.generate_content_recommendations()
        assert social_recs["ranking_basis"] == "social"

    def test_funnel_rankings_are_project_scoped(self, store, pm):
        from data.atomic_io import atomic_write_json

        alpha = pm.create_project("Alpha Rank", slug="alpha-rank", platforms=["linkedin"])
        beta = pm.create_project("Beta Rank", slug="beta-rank", platforms=["linkedin"])
        for project, set_id in ((alpha, "111"), (beta, "222")):
            settings = pm.get_project_settings(project.project_id)
            settings["social_profiles"] = [
                {
                    "platform": "linkedin",
                    "provider": "typefully",
                    "account_id": f"typefully_{set_id}_linkedin",
                    "enabled": True,
                }
            ]
            pm.save_project_settings(project.project_id, settings)

        FunnelAttributionStore(store).import_conversions(
            alpha.project_id,
            [{"event": "signup", "pillar": "alpha-pillar", "count": 5, "hook_type": "alpha-hook"}],
        )
        atomic_write_json(
            store.data_dir / "typefully_metrics.json",
            {
                "a1": {
                    "project_id": alpha.project_id,
                    "social_set_id": "111",
                    "pillar": "alpha-pillar",
                    "hook_type": "alpha-hook",
                    "metrics": {"impressions": 50},
                    "calculated_metrics": {"engagement_rate": 2.0},
                },
                "b1": {
                    "project_id": beta.project_id,
                    "social_set_id": "222",
                    "pillar": "beta-only-pillar",
                    "hook_type": "beta-only-hook",
                    "metrics": {"impressions": 900},
                    "calculated_metrics": {"engagement_rate": 9.0},
                },
                "b2": {
                    "project_id": beta.project_id,
                    "social_set_id": "222",
                    "pillar": "beta-only-pillar",
                    "hook_type": "beta-only-hook",
                    "metrics": {"impressions": 800},
                    "calculated_metrics": {"engagement_rate": 8.0},
                },
            },
        )
        recs = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(store.data_dir),
            store=store,
            project_id=alpha.project_id,
        ).generate_content_recommendations()
        pillars = [
            item["pillar"]
            for item in (recs.get("pillars_to_increase") or [])
            + (recs.get("pillars_to_decrease") or [])
        ]
        hooks = [item["hook_type"] for item in recs.get("hooks_to_use") or []]
        assert "beta-only-pillar" not in pillars
        assert "beta-only-hook" not in hooks
        assert recs["data_quality"]["total_posts"] == 1

        no_sets = pm.create_project("No Sets Rank", slug="no-sets-rank", platforms=["linkedin"])
        empty = AnalyticsOptimizer(
            {},
            {},
            data_dir=str(store.data_dir),
            store=store,
            project_id=no_sets.project_id,
        ).generate_content_recommendations()
        empty_pillars = [
            item["pillar"]
            for item in (empty.get("pillars_to_increase") or [])
            + (empty.get("pillars_to_decrease") or [])
        ]
        assert "beta-only-pillar" not in empty_pillars
        assert "alpha-pillar" not in empty_pillars
        assert empty["data_quality"]["total_posts"] == 0

    def test_utm_never_injects_missing_extra_urls(self):
        original = "Read the essay on the site."
        tagged = tag_outbound_links(
            original,
            platform="linkedin",
            pillar="education",
            review_id="rev-1",
        )
        assert tagged == original
        assert "http" not in tagged
