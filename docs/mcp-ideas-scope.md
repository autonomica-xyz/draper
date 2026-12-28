# MCP Ideas Scope (Idea Lab)

## Design

Use the **same** streamable-http URL (`/mcp`) with **different bearer tokens**.

| Approach | Choice |
| --- | --- |
| URL | Same `/mcp` (no `/mcp/ideas` path) |
| Isolation | Per-agent/project bearer token |
| Tool surface | Token `mcp_scope`: `full` (default) or `ideas` |
| Project binding | Token `project_roles` + project `mcp_config.enabled` |

**Why same URL:** Cursor and agents already speak remote MCP over one route; scoping via bearer avoids infra/path changes and reuses existing project tokens (`mcp_enabled`).

### Ideas allowlist

When `mcp_scope=ideas`, only these tools are listed and callable:

- `list_projects`, `get_current_project`
- `add_source_material`, `list_source_materials`, `get_source_material`
- `enrich_source_material`, `enrich_all_materials`
- `generate_ideas`, `trigger_idea_mining`
- `list_content_ideas`, `get_content_idea`, `evaluate_idea`

Not allowed: `publish_content`, `decline_content`, jobs, settings, brand voice updates, etc.

Cross-project `project_id` arguments are rejected via existing role checks.

## Mint a token (CLI)

On the app host (or any checkout with the live `DRAPER_DATA_DIR`):

```bash
# Ideas-only token bound to one project (slug or id)
draper tokens create \
  --project brandco \
  --role editor \
  --scope ideas \
  --mcp \
  --label "Idea Lab Brandco"

draper tokens create \
  --project acme \
  --role editor \
  --scope ideas \
  --mcp \
  --label "Idea Lab Acme"
```

The raw token is printed **once**. Store it in your secret manager / Cursor env — never commit it.

Also enable project MCP if needed (CLI create enables it when `--mcp` is set):

```bash
# Optional inspect
draper tokens list --project brandco
```

API equivalent (owner/admin dashboard token):

```bash
curl -X POST "$DASHBOARD/api/projects/PROJECT_ID/access/tokens" \
  -H "Authorization: Bearer $DRAPER_DASHBOARD_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"label":"Idea Lab","role":"editor","mcp_enabled":true,"mcp_scope":"ideas"}'
```

Env-token alternative (single project connector):

```bash
export DRAPER_MCP_TOKEN="..."
export DRAPER_MCP_PROJECT_ID="brandco-c3d4e5f6"
export DRAPER_MCP_ROLE=editor
export DRAPER_MCP_SCOPE=ideas
```

## Connect Cursor

`~/.cursor/mcp.json` (or project `.mcp.json`):

```json
{
  "mcpServers": {
    "draper-ideas-brandco": {
      "url": "https://draper.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${DRAPER_MCP_TOKEN_BRANDCO_IDEAS}"
      }
    },
    "draper-ideas-acme": {
      "url": "https://draper.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${DRAPER_MCP_TOKEN_ACME_IDEAS}"
      }
    }
  }
}
```

Replace placeholders with minted tokens (or env var expansion supported by your Cursor build).

## Connect another agent

Same URL + bearer. Example env for an agent runtime:

```bash
MCP_URL=https://draper.example.com/mcp
MCP_TOKEN=<ideas-scope project token>
```

Agent MCP config shape (illustrative):

```json
{
  "mcpServers": {
    "draper-ideas": {
      "transport": "streamable-http",
      "url": "https://draper.example.com/mcp",
      "headers": {
        "Authorization": "Bearer <ideas-scope project token>"
      }
    }
  }
}
```

Existing full-access connectors keep `mcp_scope=full` (every tool their role allows). Mint **new** ideas-scoped tokens for Idea Lab rather than reusing full tokens.
