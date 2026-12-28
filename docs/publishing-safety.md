# Publishing Safety and Growth Features

What Draper checks before a draft leaves the queue, the per-project settings
that control it, and the optional growth features built on top.

## Approve and schedule are separate steps

Approving a draft does not publish it. The approve endpoint and the MCP
`approve_content` tool schedule only when you pass `publish=true`, and
scheduling needs either a `scheduled_date` or `use_next_slot=true`. The
dashboard's approve button sends these for you.

## Checks before every publish

Every provider path runs the same checks first. A failing draft stays in
Draper, and the reason is shown on the review.

| Check | Blocks |
| --- | --- |
| Pre-publish gate | Empty text, LLM error output, unfilled placeholders, raw JSON, LinkedIn copy under 40 characters, near-duplicates of recent posts, platform-constraint violations. |
| Truth-Lint | Banned claims, redaction terms, prices that do not match your approved pricing, unreachable URLs. Numbers without a source warn by default. |
| Daily queue cap | Posts over the project's cap. Off until you set one. Items with `priority: launch` bypass it. |

Truth-Lint requests each URL in a draft to confirm it responds. Private and
loopback addresses are never requested. Set `url_verify: false` in the
project's truth locks to turn this off.

### Truth locks

Stored per project. Manage them with the MCP tools `get_truth_locks`,
`update_truth_locks` and `import_truth_locks` (JSON or YAML), and test a draft
with `run_truth_lint`.

```json
{
  "approved_facts": ["Acme supports SSO on every plan"],
  "pricing": ["$20"],
  "banned_claims": ["market leader"],
  "redaction_terms": ["internal codename"],
  "unattributed_numbers": "warn",
  "url_verify": true
}
```

## Project settings

These keys live in the project's settings.

| Key | Default | Effect |
| --- | --- | --- |
| `ban_founder_voice` | `true` | Tells the generator to avoid first-person copy, and drops drafts with openers such as "I found". Set `false` for a personal account. |
| `founder_first_person` | `false` | Asks for first-person copy. Needs `ban_founder_voice: false`. |
| `ban_brand_drift` | `true` | Tells the generator not to promote other brands or products. |
| `platform_constraints` | all `true` | `x_premium`, `allow_links_in_first_post`, `allow_mentions_in_quotes`. Set `x_premium: false` to enforce the 280-character limit. |
| `daily_queue_cap` | unset | Hard limit on posts per day. |
| `generation_pipeline` | off | `{"two_pass": true}` turns on two-pass generation (below). |
| `reply_mode` | `schedule` | `handoff` prepares replies for a person to post by hand. |
| `reply_guardrails` | see [replies](replies.md) | Reply pacing, banned phrases, cross-brand mentions. |
| `quote_angles` | comparison, data, wit, contrarian | Angles to rotate through, each with a cooldown. |
| `postiz_*` | off | See [Postiz](postiz.md). |

MCP has a tool for `platform_constraints` (`update_platform_constraints`) and
for `postiz_enabled` (`postiz_set_enabled`). There is no form or command for
the rest yet, so set them from Python in the install directory:

```python
from projects.manager import ProjectManager

pm = ProjectManager()
project = pm.get_project_by_name("mybrand")
settings = pm.get_project_settings(project.project_id)
settings["ban_founder_voice"] = False
settings["founder_first_person"] = True
pm.save_project_settings(project.project_id, settings)
```

Drafts with an invented percentage, or a phrase such as "risk-free" or
"guaranteed", are dropped whatever the voice settings are.

## Two-pass generation

With `two_pass` on, the generator first extracts the facts from your source
material, then writes using only those facts. A critic model scores the draft.
Low-scoring drafts are rewritten up to two times, then quarantined instead of
reaching your review queue. Release one with `unquarantine_content`.

Set `REVIEWER_LLM_MODEL` to use a model from a different provider as critic.

## Quotes and handoff

`create_quote_draft` drafts a quote post and rotates the angle. When X does not
let a reply be scheduled through Typefully, Draper puts it in the handoff queue
(`list_handoff_queue`) with an expiry time. Post it yourself, then record it
with `mark_handoff`.

## Attribution, co-writing and audit

- **UTM tags** are added to links on channels that carry them. Links in X posts
  are left alone when the project disallows links in the first post.
- **Funnel attribution** joins Plausible visits, Search Console rows and
  conversion events to pillars and posts. Import them with the
  `import_*` MCP tools, or set `PLAUSIBLE_API_KEY` and use
  `sync_plausible_metrics`.
- **Search Console opportunities** become Idea Lab ideas with
  `import_gsc_opportunities`.
- **Co-writing** (`compile_cowrite`) builds a sourced long-form brief with
  marked slots for your own take.
- **Weekly approval pack** (`get_weekly_approval_pack`) lists what is waiting
  across projects.
- **Audit log** (`get_audit_log`) records approvals, schedules, publishes,
  declines and changes to truth locks.

## Learning from review feedback

`draper mine-feedback --project mybrand` turns your past approve, decline and
fix notes into learning patterns. Add `--update-brand-voice` to also write a
"Learned from review feedback" section into the project's brand voice.
