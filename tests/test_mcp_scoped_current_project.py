"""Scoped MCP tokens must never resolve to an out-of-scope current_project."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="draper-mcp-scoped-"))
os.environ["DRAPER_DATA_DIR"] = str(TEST_DATA_DIR)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture()
def acme_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DRAPER_PROJECT_ID", raising=False)

    from data.sqlite_store import SQLiteStore
    from services.access_control import Principal
    from services.project_service import ProjectService
    import mcp_server.server as server

    store = SQLiteStore(data_dir=str(tmp_path))
    ps = ProjectService(data_dir=str(tmp_path))
    brandco = ps.create_project("brandco", description="out of scope")
    founder = ps.create_project("acme-founder", description="founder")
    labs = ps.create_project("acme-labs", description="labs")

    for pid in (founder.project_id, labs.project_id, brandco.project_id):
        store.set_project_mcp_config(
            pid, {"enabled": True, "allowed_tools": [], "max_role": "editor"}
        )

    # Global current stuck on Brandco (the original bug).
    ps.set_current_project(brandco.project_id)

    principal = Principal(
        token_id="tok_acme_mcp",
        label="acme scoped",
        project_roles={
            founder.project_id: "editor",
            labs.project_id: "editor",
        },
        mcp_enabled=True,
        mcp_scope="full",
    )

    monkeypatch.setattr(server, "STORE", store)
    monkeypatch.setattr(server, "PROJECT_MANAGER", ps)
    monkeypatch.setattr(server, "_current_mcp_principal", lambda: principal)

    return {
        "store": store,
        "ps": ps,
        "server": server,
        "principal": principal,
        "brandco": brandco,
        "founder": founder,
        "labs": labs,
    }


class TestScopedCurrentProject:
    def test_get_system_status_never_reports_out_of_scope(self, acme_scope):
        server = acme_scope["server"]
        brandco = acme_scope["brandco"]
        founder = acme_scope["founder"]
        labs = acme_scope["labs"]

        status = server.get_system_status()
        assert status["status"] == "ok"
        assert status["project_count"] == 2
        assert status["current_project"] != brandco.project_id
        assert status["current_project"] in {founder.project_id, labs.project_id}

    def test_get_current_project_defaults_in_scope(self, acme_scope):
        server = acme_scope["server"]
        brandco = acme_scope["brandco"]
        founder = acme_scope["founder"]
        labs = acme_scope["labs"]

        current = server.get_current_project()
        assert current["project_id"] != brandco.project_id
        assert current["project_id"] in {founder.project_id, labs.project_id}

    def test_set_current_project_persists_per_token(self, acme_scope):
        server = acme_scope["server"]
        store = acme_scope["store"]
        principal = acme_scope["principal"]
        founder = acme_scope["founder"]
        labs = acme_scope["labs"]
        brandco = acme_scope["brandco"]
        ps = acme_scope["ps"]

        result = server.set_current_project(labs.project_id)
        assert result["success"] is True
        assert result["scope"] == "token"
        assert store.get_mcp_current_project_id(principal.token_id) == labs.project_id
        # Global current stays Brandco — scoped selection must not clobber it.
        assert ps.get_current_project_id() == brandco.project_id

        current = server.get_current_project()
        assert current["project_id"] == labs.project_id

        server.set_current_project(founder.project_id)
        assert server.get_current_project()["project_id"] == founder.project_id

    def test_set_current_project_rejects_out_of_scope(self, acme_scope):
        from services.access_control import AccessDeniedError

        server = acme_scope["server"]
        brandco = acme_scope["brandco"]
        with pytest.raises(AccessDeniedError):
            server.set_current_project(brandco.project_id)

    def test_empty_scope_returns_clear_message(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("DRAPER_PROJECT_ID", raising=False)
        from data.sqlite_store import SQLiteStore
        from services.access_control import Principal
        from services.project_service import ProjectService
        import mcp_server.server as server

        store = SQLiteStore(data_dir=str(tmp_path))
        ps = ProjectService(data_dir=str(tmp_path))
        principal = Principal(
            token_id="tok_empty",
            label="empty",
            project_roles={},
            mcp_enabled=True,
            mcp_scope="full",
        )
        monkeypatch.setattr(server, "STORE", store)
        monkeypatch.setattr(server, "PROJECT_MANAGER", ps)
        monkeypatch.setattr(server, "_current_mcp_principal", lambda: principal)

        current = server.get_current_project()
        assert current["project_id"] is None
        assert "No in-scope project" in current["message"]
