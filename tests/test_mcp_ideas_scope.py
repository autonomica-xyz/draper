"""MCP ideas-scope: token allowlist + project binding."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="draper-mcp-ideas-"))
os.environ["DRAPER_DATA_DIR"] = str(TEST_DATA_DIR)

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture()
def store_and_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
    from data.sqlite_store import SQLiteStore
    from services.project_service import ProjectService

    store = SQLiteStore(data_dir=str(tmp_path))
    ps = ProjectService(data_dir=str(tmp_path))
    alpha = ps.create_project("Alpha Ideas", description="bound project")
    beta = ps.create_project("Beta Other", description="other project")
    store.set_project_mcp_config(
        alpha.project_id,
        {"enabled": True, "allowed_tools": [], "max_role": "editor"},
    )
    store.set_project_mcp_config(
        beta.project_id,
        {"enabled": True, "allowed_tools": [], "max_role": "editor"},
    )
    return store, ps, alpha, beta


def _ideas_principal(project_id: str):
    from services.access_control import Principal

    return Principal(
        token_id="tok_ideas_test",
        label="ideas test",
        project_roles={project_id: "editor"},
        mcp_enabled=True,
        mcp_scope="ideas",
    )


def _full_principal(project_id: str):
    from services.access_control import Principal

    return Principal(
        token_id="tok_full_test",
        label="full test",
        project_roles={project_id: "editor"},
        mcp_enabled=True,
        mcp_scope="full",
    )


class TestToolAllowlistHelpers:
    def test_ideas_scope_returns_allowlist(self):
        from mcp_server.server import IDEAS_MCP_TOOLS, _tool_allowlist_for_principal

        allow = _tool_allowlist_for_principal(_ideas_principal("p1"))
        assert allow == set(IDEAS_MCP_TOOLS)
        assert "publish_content" not in allow
        assert "add_source_material" in allow

    def test_full_scope_unrestricted(self):
        from mcp_server.server import _tool_allowlist_for_principal

        assert _tool_allowlist_for_principal(_full_principal("p1")) is None


class TestIdeasScopeEnforcement:
    def test_ideas_token_cannot_publish(self, store_and_projects, monkeypatch):
        store, ps, alpha, _beta = store_and_projects
        import mcp_server.server as server
        from services.access_control import AccessDeniedError

        monkeypatch.setattr(server, "STORE", store)
        monkeypatch.setattr(server, "PROJECT_MANAGER", ps)
        monkeypatch.setattr(
            server, "_current_mcp_principal", lambda: _ideas_principal(alpha.project_id)
        )

        with pytest.raises(AccessDeniedError, match="not allowed"):
            server._assert_mcp_tool_allowed("publish_content")

        # publish_content checks review access which also asserts tool allowlist.
        with pytest.raises(AccessDeniedError, match="not allowed"):
            server._check_mcp_project(alpha.project_id, "publisher", "publish_content")

    def test_ideas_token_cannot_touch_other_project(self, store_and_projects, monkeypatch):
        store, ps, alpha, beta = store_and_projects
        import mcp_server.server as server

        monkeypatch.setattr(server, "STORE", store)
        monkeypatch.setattr(server, "PROJECT_MANAGER", ps)
        monkeypatch.setattr(
            server, "_current_mcp_principal", lambda: _ideas_principal(alpha.project_id)
        )

        with pytest.raises(Exception) as excinfo:
            server.list_source_materials(project_id=beta.project_id)
        msg = str(excinfo.value).lower()
        assert "forbidden" in msg or "access" in msg or "not allowed" in msg

    def test_ideas_token_can_add_and_list_source_material(
        self, store_and_projects, monkeypatch
    ):
        store, ps, alpha, _beta = store_and_projects
        import mcp_server.server as server
        from services.idea_lab import IdeaLabService

        idea_lab = IdeaLabService(store)
        monkeypatch.setattr(server, "STORE", store)
        monkeypatch.setattr(server, "PROJECT_MANAGER", ps)
        monkeypatch.setattr(server, "IDEA_LAB", idea_lab)
        monkeypatch.setattr(
            server, "_current_mcp_principal", lambda: _ideas_principal(alpha.project_id)
        )

        added = server.add_source_material(
            title="Seed note",
            text_content="A useful insight for Idea Lab.",
            project_id=alpha.project_id,
        )
        assert isinstance(added, dict)
        material_id = added.get("material_id") or (added.get("material") or {}).get("material_id")
        assert material_id

        listed = server.list_source_materials(project_id=alpha.project_id)
        assert listed["count"] >= 1
        assert any(
            (item.get("title") == "Seed note")
            or (getattr(item, "title", None) == "Seed note")
            for item in listed.get("items", [])
        )


class TestTokenPersistenceAndCli:
    def test_create_access_token_persists_mcp_scope(self, store_and_projects):
        store, _ps, alpha, _beta = store_and_projects
        record = store.create_access_token(
            label="ideas token",
            project_roles={alpha.project_id: "editor"},
            mcp_enabled=True,
            mcp_scope="ideas",
        )
        assert record["mcp_scope"] == "ideas"
        assert record["mcp_enabled"] is True
        loaded = store.get_access_token(record["token_id"])
        assert loaded["mcp_scope"] == "ideas"

    def test_cli_tokens_create_ideas(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DRAPER_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("DRAPER_ALLOW_UNAUTHENTICATED_LOCAL", "1")
        from services.project_service import ProjectService
        from data.sqlite_store import SQLiteStore
        import cli as cli_mod

        ps = ProjectService(data_dir=str(tmp_path))
        project = ps.create_project("Cli Scope Project")
        store = SQLiteStore(data_dir=str(tmp_path))
        store.set_project_mcp_config(
            project.project_id, {"enabled": True, "allowed_tools": [], "max_role": "editor"}
        )

        args = SimpleNamespace(
            project=project.project_id,
            role="editor",
            scope="ideas",
            mcp=True,
            label="Idea Lab test",
            data_dir=str(tmp_path),
        )
        # Capture stdout
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_mod.cmd_tokens_create(args)
        assert rc == 0
        payload = json.loads(buf.getvalue())
        assert payload["success"] is True
        assert payload["mcp_scope"] == "ideas"
        assert payload["mcp_enabled"] is True
        assert payload["token"].startswith("draper_")
