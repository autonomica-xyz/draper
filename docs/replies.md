# Replies as a Growth Lever

Replies are first-class content items
in Draper. They go through the same review workflow as posts, publish to
Typefully as *reply* drafts (pinned to the target post), are paced by
per-project guardrails, sync their own engagement metrics, and feed
top performers back into the Idea Lab.

Everything is **per project** (project isolation): reply history, pacing
windows, brand bans, cross-brand lists, target lists, and metrics are
never shared across projects.

> **Postiz:** replies can also be scheduled through the Postiz publisher
> for non-X platforms, with the same guardrails. Postiz cannot reply to
> third-party posts (only follow-up comments on our own posts); see
> [`docs/postiz.md`](postiz.md) §10.

---

## 1. The reply content type

A reply is an ordinary review record whose `post_data` carries:

| Field                 | Meaning                                             |
|-----------------------|-----------------------------------------------------|
| `content_type`        | `"reply"`                                           |
| `reply_to_url`        | URL of the target post (required; the Typefully v2 reply setting) |
| `reply_to_post_id`    | Optional target post id (used when no URL)          |
| `reply_target_author` | Target author handle (drives per-author caps)       |
| `platform`            | `twitter` / `x` (both normalize to the project's Twitter social set) |

### Publishing (Typefully v2)

Scheduling a reply goes through the normal review workflow
(`approve` → `schedule`), which routes to Typefully
`POST /social-sets/{id}/drafts` with the reply-to setting, using the
project's existing social set mapping (`social_profiles` or the legacy
`twitter_social_set_id` config):

```json
{
  "platforms": {
    "x": {
      "enabled": true,
      "posts": [{"text": "..."}],
      "settings": {"reply_to_url": "https://x.com/.../status/123"}
    }
  },
  "publish_at": "2026-10-16T16:22:00+00:00"
}
```

Replies are never thread-split — a reply is a single post box.

### Migration

Additive only. Reply records live in the existing `reviews` table
(inside `record_json`), so no reviews-table change is needed. A new
`reply_targets` table (see §7) is created with `CREATE TABLE IF NOT
EXISTS` and marked with the `schema_reply_targets_v1` meta flag; existing
databases and rows are untouched.

---

## 2. MCP tools

| Tool                  | Role      | What it does |
|-----------------------|-----------|--------------|
| `create_reply_draft`  | editor    | Create a guarded reply draft (pending_review). Aliased as `add_reply`. |
| `list_replies`        | viewer    | List reply drafts (status filter). |
| `schedule_reply`      | publisher | Approve + schedule a reply with pacing guardrails; auto-computes a compliant slot when no time is given. |
| `sync_reply_metrics`  | publisher | Queue the per-reply metrics sync job. |
| `find_reply_targets`  | editor    | X target search (feature-flagged, see §6). Returns a clear "disabled" message when off. |
| `import_reply_targets`| editor    | Import a target list (inline or JSON path). |
| `import_feedback_log` | editor    | Import a reply feedback log (approve / edit / kill + reason, edit diffs stored). |
| `get_approval_digest` | viewer    | Pending replies + posts per project; optional webhook post. |
| `unstick_scheduled`   | admin     | Reconcile reviews stuck in `scheduled` (dry-run by default). |

Existing `approve_content`, `decline_content`, and `request_fix` work on
replies unchanged (they are review records). Every reply transition is
tagged `kind=reply` in its feedback history, so `mine_feedback_learning`
includes reply feedback alongside post feedback (the miner also reports
`reply_events` counts).

Feedback stored per reply (approve / edit / kill + reason and the edit
diff) is preserved: edited replies keep a `needs_work` history entry with
a unified `edit_diff`, followed by the approval entry.

---

## 3. Guardrails (`services/reply_guardrails.py`)

Defaults (all overridable per project in settings under
`reply_guardrails`):

| Setting                        | Default | Meaning |
|--------------------------------|---------|---------|
| `daily_cap`                    | 12      | Max scheduled replies per project per day. |
| `min_spacing_minutes`          | 20      | Minimum gap between scheduled replies. |
| `jitter_minutes`               | 10      | Random 0–10 min delay added when computing a slot. |
| `max_per_author_per_day`       | 1       | Max replies to one target author per day. |
| `allow_links`                  | false   | Links are blocked in replies by default. |
| `duplicate_similarity_threshold` | 0.8   | difflib/shingle similarity above this blocks. |
| `duplicate_check_window`       | 50      | Compare against the last N replies. |
| `banned_phrases`               | `[]`    | Project brand-voice hard bans / banned claims (substring, case-insensitive). |
| `cross_brand_mentions`         | `[]`    | Other brands/handles that must never be mentioned. |
| `top_performer_threshold`      | 10      | Engagements needed to promote a reply to Idea Lab source material. |

The brand-safety check also applies the shared hard-ban gates (guaranteed/
risk-free wording, invented percentages) — the same rules as the generate
hard bans. Both use the compiled patterns in `services.content_quality`,
so the two gates stay in sync.

Violations are returned as clear coded errors:
`daily_cap_exceeded`, `min_spacing_violation`, `author_cap_exceeded`,
`link_not_allowed`, `near_duplicate`, `brand_ban_violation`,
`cross_brand_mention`, `empty_reply`. Content violations block at
creation; pacing violations block at scheduling (and come with a
`suggested_time` that would comply).

Example settings:

```json
{
  "reply_guardrails": {
    "daily_cap": 8,
    "min_spacing_minutes": 30,
    "allow_links": false,
    "banned_phrases": ["moon math", "guaranteed"],
    "cross_brand_mentions": ["@competitor", "CompetitorInc"]
  }
}
```

---

## 4. Reply metrics (`services/reply_metrics.py`)

`sync_reply_metrics` (MCP tool → job → worker):

1. fetches Typefully draft stats for the project's social sets,
2. stores `reply_metrics` (`impressions`, `likes`, `retweets`, `replies`,
   `engagement`, `engagement_rate`, `draft_status`, `synced_at`) on each
   reply record with a `draft_id`,
3. marks replies `published` when the provider shows them published,
4. adds replies whose engagement ≥ `top_performer_threshold` to the Idea
   Lab as source material (tagged `kind=reply,top_reply`, deduplicated).

---

## 5. Approval digest

* Function: `services.approval_digest.ApprovalDigestService.build_digest`
* MCP tool: `get_approval_digest`
* Dashboard JSON: `GET /api/approval-digest[?project_id=…][&post=1]`
* CLI: `draper digest [--project P] [--json] [--post]`

The digest lists pending replies and posts per project, including
`needs_work` items and approved items with scheduling errors.

**Webhook posting is OFF by default.** Set `DRAPER_DIGEST_WEBHOOK_URL`
(Slack incoming-webhook URL or Telegram bot API URL; for Telegram also
set `DRAPER_DIGEST_TELEGRAM_CHAT_ID`) to enable. Unset ⇒ no HTTP calls.

Systemd example (daily, 06:00 UTC): `draper-digest.timer` +
`draper-digest.service` in the repo root.

---

## 6. X.com ingestion (`integrations/x_api.py` + `services/reply_targeting.py`)

Double-gated, **both default OFF**:

1. env `DRAPER_X_SEARCH_ENABLED` (truthy), **and**
2. per-project setting `x_search_enabled: true`.

When either is off, `find_reply_targets` returns a clear "disabled"
message and **no HTTP calls are made at all** (the X client is never even
constructed). The bearer token is read from env `X_API_BEARER_TOKEN`
only.

Additional project settings:

| Setting              | Meaning                                              |
|----------------------|------------------------------------------------------|
| `x_search_user_id`   | X user id for the mentions timeline (skipped when unset) |
| `x_search_keywords`  | Topic keywords for recent search (`k1 OR k2`)         |
| `x_search_own_handle`| Own handle; own posts are never targeted (falls back to `platforms.twitter.account_handle`) |

Scoring (higher = better target): mention +30, posted <2h ago +25,
author followers in 1k–200k +20, project keyword match +15, open thread
(`reply_settings: everyone`) +10. Scored targets are stored in the
project's `reply_targets` (deduplicated by URL).

---

## 7. Imports

`draper replies import-targets <file.json>` or MCP
`import_reply_targets` accept either shape:

```json
[{"url": "https://x.com/...", "reply": "suggested text", "author": "@a"}]
```

or two-element `[url, suggested_reply]` arrays:

```json
[["https://x.com/...", "suggested text"], ...]
```

`draper replies import-feedback <file.json>` or MCP
`import_feedback_log` accepts JSON or JSONL entries:

```json
{
  "url": "https://x.com/.../status/1",
  "author": "@someone",
  "draft": "original draft",
  "edited_content": "final text",
  "action": "approved | edited | killed",
  "reason": "why",
  "timestamp": "2026-10-15T09:00:00+00:00"
}
```

Killed replies become `declined` records with negative tags mined from
the reason; edited replies keep the edit diff; all carry `kind=reply`.

---

## 8. Unstick (admin)

Items stuck in `scheduled` that never reached Typefully dead-end every
later action with `INVALID_TRANSITION`.

* CLI: `draper unstick [--project P] [--apply]` (dry-run by default)
* MCP: `unstick_scheduled(project_id?, dry_run=True)` (admin tokens only)

For each stuck item the reconciler checks the provider draft state and
plans: `mark_published` (draft published), `leave_scheduled` (draft
exists; also used when the provider is unreachable — never guess), or
`reset_to_pending_review` (no draft — the item never reached a provider).
Applied actions append a `Reconciler unstick: …` feedback-history entry.

---

## 9. Environment variables

| Variable                          | Default | Purpose |
|-----------------------------------|---------|---------|
| `DRAPER_X_SEARCH_ENABLED`         | unset (off) | Global X-search gate (project setting still required). |
| `X_API_BEARER_TOKEN`              | unset  | X API v2 bearer token (env only). |
| `DRAPER_DIGEST_WEBHOOK_URL`       | unset (off) | Digest webhook (Slack/Telegram). |
| `DRAPER_DIGEST_TELEGRAM_CHAT_ID`  | unset  | Chat id for Telegram webhooks. |
| `DRAPER_POSTIZ_ENABLED`           | unset (off) | Postiz global gate; see docs/postiz.md (with `POSTIZ_URL`, `POSTIZ_API_KEY`/`POSTIZ_API_KEY_FILE`). |

## 10. CLI quick reference

```
draper replies list [--project P] [--status S] [--limit N]
draper replies create <reply_to_url> <content> [--author @handle] [--project P]
draper replies import-targets <path.json> [--project P]
draper replies import-feedback <path.json> [--project P]
draper digest [--project P] [--json] [--post]
draper unstick [--project P] [--apply]
```
