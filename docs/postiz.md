# Postiz Publisher (second publishing provider, OFF by default)

[Postiz](https://docs.postiz.com) is a self-hosted social scheduler. Draper
supports it as a **second publishing provider alongside Typefully**: any
platform Typefully does not cover (reddit, instagram, facebook, youtube,
tiktok, pinterest, telegram, discord, gmb, threads, bluesky, mastodon,
lemmy, ...) can be scheduled through a Postiz instance.

Postiz is **OFF by default, twice over**: a global env flag AND a
per-project flag must BOTH be on before anything is published. With either
switch off, every publish returns a clean failure and makes **zero HTTP
calls**.

---

## 1. Architecture

```
ReviewWorkflow (approve -> schedule)
    |
    v
ProjectPublishingService.publish_record()          services/publishing_service.py
    |-- routing: typefully default for x/linkedin;
    |   other platforms -> "postiz" when the project opted in
    |-- Postiz pre-publish gate (NO HTTP on refusal):
    |     both flags, instance isolation, cross-brand channel reuse,
    |     third-party reply refusal, reply guardrails/pacing
    v
PostizProvider (integrations/postiz_provider.py)   PublishingProvider impl
    |-- PostizClient: raw-key auth, timeouts, backoff retries (5xx/429)
    |-- payload build + required-settings validation
    v
Postiz public API  {POSTIZ_URL}/api/public/v1
```

Support services:

* `services/postiz_service.py` — configuration resolution,
  dedicated-instance isolation, cross-brand validation, channel mappings, guardrail bridge,
  dry-run payload building, status/analytics sync.
* `mcp_server/server.py` — the `postiz_*` MCP tools (see §6).

## 2. Environment variables (names only — put values in `.env`)

| Variable            | Purpose |
|---------------------|---------|
| `DRAPER_POSTIZ_ENABLED` | Global gate. Unset/false = Postiz off everywhere. |
| `POSTIZ_URL`        | Base URL of the (shared) Postiz instance, e.g. `https://postiz.example.com`. The client appends `/api/public/v1`. |
| `POSTIZ_API_KEY`    | Postiz API key. Sent as the RAW `Authorization` header value (Postiz public API: **no** `Bearer` prefix). Never logged. |
| `POSTIZ_API_KEY_FILE` | Alternative: path to a file containing the key. |

Credential resolution order (per project): per-project secret
`postiz` (`{"url": ..., "api_key": ...}`) → `POSTIZ_API_KEY` env →
`POSTIZ_API_KEY_FILE`. The per-project override is what allows a separate
Postiz instance per brand (and is **mandatory** for projects flagged
`postiz_dedicated_instance`, see §4).

## 3. Per-project settings

Stored in the project's settings (same place as `x_search_enabled` etc.;
manage via MCP `postiz_set_enabled` / `postiz_set_channel_mapping`):

| Setting              | Meaning |
|----------------------|---------|
| `postiz_enabled`     | Per-project gate. Default `false`. Both this AND `DRAPER_POSTIZ_ENABLED` must be on. |
| `postiz_dedicated_instance` | Forbid the shared instance for this project (see §4). Default `false`. |
| `postiz_channels`    | Map of Draper platform → `{"integration_id": "...", "settings": {...}, "enabled": bool, "identifier": "reddit"}`. `settings` are the default provider settings merged into every post for that channel. `identifier` (Postiz provider id: `x`, `reddit`, `telegram`, ...) is auto-detected when the instance is reachable and used for `settings.__type`. |
| `postiz_customer_id` | Optional Postiz "customer" group used to filter `GET /integrations` listings. |

Provider settings are merged per request:
`mapping.settings` + per-request overrides (MCP `provider_settings`), with
`__type` pinned to the channel identifier. **Required fields are never
invented** — if a provider needs settings that are missing, the publish
fails with a clear `invalid_settings` error *before* calling the API:

| Postiz provider | Required settings |
|-----------------|-------------------|
| `reddit`        | `subreddit` list: `[{"value": {"subreddit": "name", "title": "...", "type": "self", "url": "", "is_flair_required": false, "flair": null}}]` |
| `youtube`       | `title`, `type` |
| `pinterest`     | `board` |
| `discord`       | `channel` |
| everything else | just `{"__type": "<identifier>"}` (e.g. `x` typically adds `who_can_reply_post`) |

## 4. Dedicated-instance isolation (opt-in hard rule)

Some brands must never share publishing infrastructure with the others. Set
`postiz_dedicated_instance: true` on such a project (MCP
`postiz_set_enabled project_id=... enabled=true dedicated_instance=true`)
and it can **never** use the shared Postiz instance. If a flagged project
has `postiz_enabled` or channel mappings but does NOT have
its own per-project `postiz` secret with a URL **different** from the
global `POSTIZ_URL`, every publish/mapping change is refused with a clear
error and no HTTP call. Cross-brand channel reuse checks still apply
between the dedicated instance's integrations and everyone else's.

## 5. Cross-brand channel reuse

One Postiz integration id may be mapped by **at most one project**. This
is validated on save (`postiz_set_channel_mapping`) and again before every
publish. Violations return `guardrail_blocked` with the conflicting
project named.

## 6. MCP tools

| Tool                     | Role      | What it does |
|--------------------------|-----------|--------------|
| `postiz_status`          | viewer    | Global flag, project flag, URL/key configured (yes/no — never the key), `is-connected` ping. Ping is read-only and allowed while disabled. |
| `postiz_list_channels`   | viewer    | Postiz integrations (read-only) + current project mapping. |
| `postiz_set_channel_mapping` | editor | Set/clear the per-project mapping for a platform; validates integration existence (when reachable), isolation + cross-brand rules. |
| `postiz_set_enabled`     | editor    | Toggle the per-project `postiz_enabled` setting (the env flag remains a separate, required switch). Optional `dedicated_instance` sets the isolation flag from §4. |
| `postiz_schedule`        | publisher | Schedule an approved review item or raw text. `dry_run=True` (default) returns the EXACT JSON payload for `POST /posts` without calling the API. Always passes the guardrails + isolation gates. |
| `postiz_sync_metrics`    | publisher | Run the status reconcile + per-post analytics sync for the current project. |

## 7. Enabling Postiz for a project (step by step)

1. Set the instance URL and key in `.env`:
   `POSTIZ_URL=https://postiz.example.com`, `POSTIZ_API_KEY=...`
   (or `POSTIZ_API_KEY_FILE`).
2. Turn on the global gate: `DRAPER_POSTIZ_ENABLED=1`.
3. Turn on the project: MCP `postiz_set_enabled project_id=... enabled=true`.
4. Find your integrations: MCP `postiz_list_channels`.
5. Map channels: MCP `postiz_set_channel_mapping` per platform, including
   default `settings` where the provider requires them (reddit, youtube,
   pinterest, discord — see the table in §3).
6. Dry run: MCP `postiz_schedule content="..." platform=reddit
   dry_run=true` and inspect the payload.
7. Schedule for real: `postiz_schedule ... dry_run=false` (the review item
   must be in `approved`).

## 8. Routing table

| Platform | Default provider |
|----------|------------------|
| `twitter` / `x`, `linkedin` | Typefully (unchanged) |
| `reddit`, `instagram`, `facebook`, `youtube`, `tiktok`, `pinterest`, `telegram`, `discord`, `gmb`, `threads`, `bluesky`, `mastodon`, `lemmy`, ... | Postiz when the project opted in (flag on or any mapping) and the platform is mapped; otherwise the previous behavior (Late via explicit mapping, or a clean "no provider" failure) |
| `nostr` | Nostr provider (unchanged) |

Explicit `provider_name` (e.g. Late) always wins over Postiz routing.

## 9. Guardrails (same rules as the Typefully reply path)

The Postiz path reuses `services/reply_guardrails.py` — nothing is
duplicated:

* per-project hard/brand bans (banned phrases + shared hard-ban
  regexes: guaranteed/risk-free wording, invented percentages),
* cross-brand mention block,
* for reply records, the full reply rules: daily cap (12/day default),
  min spacing (20 min) + jitter, max 1 per author/day, no links,
  near-duplicate detection.

Violations block the publish before any HTTP call with coded errors
(`brand_ban_violation`, `cross_brand_mention`, `link_not_allowed`,
`daily_cap_exceeded`, `min_spacing_violation`, `author_cap_exceeded`,
`near_duplicate`). Blocked items keep `scheduling_error` on the record so
they stay visible in the Pipeline.

## 10. Replies

* **Postiz cannot reply to third-party posts.** A reply record whose
  `reply_to_url` / `reply_to_post_id` targets an external post is refused
  with `unsupported` — before any API call.
* A reply whose `reply_to_post_id` is one of OUR OWN Postiz posts
  (verified from the store) is allowed and published as its own post.
* The idiomatic way to comment on our own posts is follow-up items at
  creation time: extra `value` entries via `follow_up_items`
  (thread parts on X, follow-up comments on providers that support them).

## 11. Post types ("now" is opt-in only)

| Request state | Postiz `type` |
|---------------|---------------|
| `scheduled_at` set | `schedule` (+ UTC `date`) |
| `as_draft` (default when no date) | `draft` |
| `auto_publish=True` and `as_draft=False` | `now` — only on explicit request; the instance's `API_LIMIT` per hour applies to creates (see your instance configuration) |

## 12. Metrics loop

`postiz_sync_metrics` (and the existing `sync_reply_metrics` job, which
now includes the Postiz branch) reconciles every record with
`published_via == "postiz"`:

| Postiz `state` | Action on the review record |
|----------------|------------------------------|
| `QUEUE` | stays `scheduled` |
| `PUBLISHED` | becomes `published`; `releaseURL` stored as the post URL (`draft_url`/`post_url`) |
| `ERROR` | back to `pending_review` with the provider error text in `scheduling_error`/`postiz_error` (Pipeline-visible) |

Per-post analytics (`GET /analytics/post/{id}`: Likes, Comments, Shares,
Impressions/Views) are stored into `reply_metrics` — the same field the
learning/feedback loop reads for Typefully replies
(`impressions`, `likes`, `shares`, `replies`, `engagement`,
`engagement_rate`, `postiz_state`, `post_url`, `synced_at`). Top
performing replies still feed the Idea Lab via the existing threshold.

The Postiz post id is stored on the review record in the existing
`draft_id` field (`published_via` distinguishes the provider), so no
schema migration was needed. The scheduled-reviews reconciler
(`unstick_scheduled`) understands Postiz records too: `PUBLISHED` →
mark published, `ERROR` → reset with the error text, `QUEUE`/`DRAFT` →
leave scheduled, unknown → never guess.

## 13. Limitations

* **No third-party replies** (see §10).
* `POST /posts` is rate-limited per hour by the instance (`API_LIMIT`). The client retries 429/5xx with backoff.
* Media: image URLs are passed through on the first `value` item; there is
  no media upload via the public API client implemented here.
* Analytics depend on the provider (some only expose Views, some
  Impressions; missing series are simply absent from the metrics).

## 14. Testing

All Postiz tests are offline (`requests` is patched). See:

* `tests/test_postiz_provider.py` — auth header (raw key), payload shapes
  (reddit / x / telegram), disabled-by-default, missing-settings error,
  dry-run payloads, third-party reply refusal, retries, analytics mapping.
* `tests/test_postiz_service.py` — both-flags gating, instance isolation
  (refused on shared instance, allowed with separate one), cross-brand
  reuse, guardrail blocks, mapping set/clear, status/analytics reconcile.
* `tests/test_postiz_routing.py` — platform routing through the publishing
  service (Typefully untouched), refusals via the review workflow.
* `tests/test_mcp_postiz_tools.py` — MCP registration + tool behavior.
