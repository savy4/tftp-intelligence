# TFTP Intelligence Engine: implementation plan

Milestone 0 output, 10 Dec 2026. Reviewed version of `TFTP-Intelligence-Action-Plan.md`. Where the two differ, this document wins.

## 1. What was inspected

- Project folder: contained only the action plan. No existing code or repository.
- Official docs checked 10 Dec 2026: X API pricing, billing and restricted-use policy; OpenAI pricing; Railway cron; Supabase free-plan pausing. Flock and Palantir newsroom URLs located by search; feed formats to be verified in Milestone 2.

## 2. Verified facts

| Topic | Current state | Effect |
|---|---|---|
| X pricing | Pay-per-use credits. Post read $0.005, user read $0.010, per resource returned. 3M post reads/month cap. Same resource billed once per UTC day ("soft guarantee"). Per-cycle spending limit available. | Plan's assumptions still hold. |
| X expansions | Billable at standard rates since 22 Nov 2026 (100 posts + `expansions=author_id` = $1.50 instead of $0.50). | No expansions by default. |
| X auto-recharge | Optional; first recharge matched up to $50. | Keep off. Set a hard spending limit. |
| X restricted use | Bans use of X data for surveillance, including tracking users or activist groups and "tracking, alerting, or monitoring sensitive events (such as protests, rallies, or community organizing meetings)". No written journalism exception. | Reading accounts as news sources is fine. Two guardrails (section 3.1). |
| X sharing | Hydrated content off-X only by non-automated means; sharing IDs/links preferred. Model training banned; third-party AI inference not addressed. | Telegram alerts use links + our own summary. X text to the AI provider off until confirmed. |
| AI provider | Switched from OpenAI to Anthropic Claude (10 Dec 2026, Matt already has a Claude API account). Web search about $10 per 1,000 searches plus tokens. Models and prices change often. | Model names, effort and prices in env. Web search capped per call and per day. |
| Railway cron | Min 5-minute interval, UTC, no minute-level guarantee; skips a run if the previous one is still active. | 5-minute dispatcher works; keep DB leases too. |
| Supabase free | Pauses after 7 days of low activity; restorable within a year. | A 5-minute job keeps it active; health report watches for gaps. |

## 3. Decisions and changes from the original plan

1. **X and activist accounts.** All candidate accounts, including activist and watchdog accounts, are read as news sources and all their posts are ingested once enabled (reposts configurable). Guardrails: no dedicated protest/organizing-event alert type (stories about such events can still surface through normal scoring), and no profiling of individuals. Describe the use case to X as news gathering.
2. **Keyword search is the main X cost risk.** One hourly query returning 10 posts each time could cost ~$36/month. Start with 2 queries every 3 hours, `max_results` 10, daily post cap per query, after a capped sample test.
3. **Leaner schema** (section 5): `alerts` + `deliveries` replace `alerts` + `notification_outbox`; topics stay in YAML; staff tables wait for Milestone 7.
4. **Deterministic screening first.** Entity/keyword match, freshness gate and dedupe before any model call. Cheap screening model next; full structured assessment only for survivors.
5. **Free government sources first:** Federal Register, USAspending, SEC EDGAR (Palantir only; Flock is private), SAM.gov, Congress.gov.
6. **Flock contracts live in local government records.** Milestone 2 picks 5-10 pilot jurisdictions with public agenda APIs (e.g. Legistar) instead of scraping arbitrary city sites.
7. **Database:** Supabase Postgres as planned, accessed as plain Postgres (psycopg + SQL migrations) so it stays portable.
8. **Telegram:** `parse_mode=HTML` with strict escaping; bot is channel admin; separate test, production and admin destinations. Admin = Matt.
9. **Event clustering:** deterministic keys first (canonical URL, contract/solicitation numbers, entity + jurisdiction + action); model-assisted matching only among recent candidates. Status changes (proposed -> approved -> awarded) create follow-up alerts.
10. **Fetch safety:** http/https only, public IPs only, redirect limit re-checked per hop, 2 MB cap, 15 s timeouts (45 s for SAM.gov, which is routinely slow).

## 4. Architecture

- Python 3.12, uv, Pydantic Settings, Typer, httpx, psycopg 3, pytest, Ruff, GitHub Actions.
- Railway cron every 5 minutes runs `tftp dispatch`: lease due sources, run within ~4 minutes, process candidates, flush the outbox, exit cleanly.
- `config/sources.yaml` and `config/topics.yaml` synced into the DB.
- Kill switches and budgets in env (see `.env.example`).

```
discover -> normalize -> persist -> freshness/provenance -> dedupe/cluster
        -> deterministic screen -> AI screen -> structured assessment
        -> score (in code) -> alert outbox -> Telegram
```

## 5. Schema (Milestone 1)

| Table | Purpose |
|---|---|
| `sources` | Type, URL/handle/query, stable ID (text), topics, priority, enabled, interval, cursor/`since_id`, last attempt/success, next due, failure count, lease owner/expiry, provenance class |
| `source_runs` | Per run: start/end, counts (new, duplicate, rejected), errors, estimated cost |
| `source_items` | Normalized posts/documents. Unique on (source_type, external_id) and canonical URL hash. Publication, update, event, discovery, retrieval timestamps (UTC) + date status |
| `events` | Clustered developments; status (proposed, solicited, awarded, modified, spent, other) |
| `event_items` | Item-to-event links |
| `evidence` | Title, publisher, URL, dates, short excerpt or page reference, verification status |
| `assessments` | Validated model output, per-dimension scores, code-computed total, model and prompt version |
| `alerts` | One per alertable event version; classification, rendered text |
| `deliveries` | Outbox attempts, Telegram message IDs, ambiguous-failure state, channel |
| `provider_usage` | Provider, endpoint, resources returned, estimated cost, source/query |
| `app_settings` | Pause flags, budget state |

Scoring (100): relevance 25, freshness 20, novelty 20, evidence 20, public impact 10, reporting opportunity 5. Breaking >= 85 plus mandatory evidence and freshness; high priority 70-84; investigative and review lanes separate.

## 6. Source registry

- `config/sources.yaml` holds all 54 X candidates, all `enabled: false`, with the plan's tiers and notes.
- Milestone 3 (with approval): one batched user lookup (~$0.54) to confirm handles and store stable IDs; propose 15-20 accounts to enable for Matt's sign-off.
- Milestone 2 finding: Flock's newsroom page mixes its own blog posts with links to outside coverage, is not in date order, and its newest item (checked Dec 2026) dated from Feb 2026. A GlobeNewswire feed was tried and dropped (guessed URL returned 400; the site blocks non-browser clients). Palantir's IR news page is JavaScript-rendered, so it is read from its public Q4 JSON press-release feed instead.
- Direct sources: Flock newsroom and GlobeNewswire releases, Palantir investor relations and EDGAR, Federal Register, USAspending, SAM.gov, plus selected investigative outlets' RSS.

## 7. Estimated monthly pilot cost

| Item | Estimate |
|---|---|
| X timelines (20 accounts x 4 posts/day, no expansions) | ~$12 |
| X keyword search (2 queries, every 3 h, capped) | ~$6-15 |
| X handle validation (once) | ~$0.54 |
| Claude API (screening + assessment, web search ~10/day) | ~$5-15 |
| Railway | ~$5 |
| Supabase (free) | $0 |
| Telegram, government APIs | $0 |
| **Total** | **~$30-50** |

Estimates, not quotes. All paid features start disabled. Ingesting *all* posts from high-volume enabled accounts raises timeline cost; per-account volume is measured during validation before enabling.

## 8. Open compliance questions

1. Does X permit sending post text to a third-party AI provider for inference? (Not addressed directly in the policy pages; training is banned, inference is a gray area.) Matt decided on 10 Dec 2026 to allow it (`X_CONTENT_TO_AI_ENABLED=true`) together with a 10-day purge of stored X post text (`X_RETENTION_DAYS`, `retention.py`).
2. X deleted-post handling: confirm current Developer Agreement obligations and implement deletion sync if required.
3. Copyright: store short excerpts and references only, not full articles.

## 9. Milestones

| # | Milestone | Gate |
|---|---|---|
| 0 | Plan | This document. Done. |
| 1 | Foundation | Scaffold, config, migrations, CLI, registry sync, tests, CI, logging. Done (PR #1). |
| 2 | Direct sources | RSS/webpage/government adapters, dates, document dedupe. Repeat runs create no duplicates; failures isolated. Done (PR #2); 9 free sources live-tested. |
| 3 | X and AI | Timeline adapter, cursors, capped search, budgets, evidence, clustering, scoring. Mocked tests pass; live calls only with approval and caps. Done (PR #3); AI provider switched to Claude; no live paid calls yet. |
| 4 | Telegram | Outbox, dry-run preview, private test delivery, pause, failure handling. Done (PR #5); test message delivered 10 Dec 2026. |
| 5 | Cloud | Railway dispatcher + Supabase; autonomous runs, leases, health report, cost caps verified. In review; see `docs/deploy.md`. |
| 6 | Pilot | ~2 weeks with staff; measure usefulness, freshness, duplicates, misses, cost. |
| 7 | Workflow | Sheets registry, Telegram claims/feedback, Jason coordination. |
| D | Settings dashboard | Plan approved 12 Dec 2026 (Telegram sign-in). PR 1 (#27, merged): settings store + change log read by the cron. PR 2: web app (`tftp web`), Log In with Telegram (OIDC), people and roles, read-only pages. PR 3: edit settings from the Settings page (role-checked, validated, reset, undo from the Change log); merged as #28. PR 4: sources (edit, add RSS/web page with live test, X accounts admin-only) and topic keywords. Then, editing, sources, deploy; one PR each. |
| 8 | Expansion | More companies/topics, briefs, optional dashboard, draft-only WordPress. |

### Milestone 1 plan (for approval)

1. Repo layout: `src/tftp/` (config, db, cli, sources, pipeline), `migrations/`, `tests/`, `config/`.
2. Typed settings with all kill switches; `tftp config validate`.
3. SQL migrations for the schema above; `tftp migrate` with a migrations table.
4. `tftp sources sync|list` from YAML into `sources`.
5. Dispatcher skeleton with DB leases and time budget (no real adapters yet).
6. Structured JSON logging with secret redaction.
7. Tests: config validation, migrations against a local Postgres (Docker), registry sync idempotency, lease contention.
8. GitHub Actions: Ruff + pytest with a Postgres service.

### Milestone 3 as built

- `budget.py`: every paid call reserves its worst-case cost first (per-provider lock; daily and monthly caps include open reservations), then records the actual cost. A cap hit is noted once per day for the M4 admin alert.
- X (`adapters/x.py`): timelines by stable user ID and capped recent search. No expansions. First run of an account fetches one small page; later runs page with `since_id`, persisting each page and saving the continuation token before the next request, so a crash resumes without re-buying posts. Reposts, replies and quotes are configurable. Search has its own daily post cap.
- AI (`ai.py`): Anthropic Messages API (official SDK) with a JSON-schema structured output, configurable effort, and server-side refusal fallback for the analysis model. Evidence is wrapped as untrusted data. Invented evidence IDs and quotes not found verbatim are dropped and lower the evidence score. Web search only when paid search is enabled, within a daily call cap, and only for breaking-eligible items.
- Pipeline (`pipeline.py`): free keyword screen (`config/topics.yaml`), then freshness, then AI (if enabled, worthwhile, and for X posts only with `X_CONTENT_TO_AI_ENABLED`), otherwise a deterministic assessment that cannot reach breaking. A budget stop or AI error falls back to deterministic scoring and keeps going.
- Events (`events.py`): cluster by shared document/contract keys, then same entity plus similar title within 72 h. Moving forward along proposed→solicited→awarded→modified→spent (or filed→ruled) bumps the event version for a follow-up alert.

### Milestone 4 as built

- `alerts.py`: the latest assessment of each event version in `ALERT_LANES` (default breaking, high_priority, investigative), assessed within `ALERT_MAX_AGE_HOURS`, becomes one alert. A new event version after an alert was sent becomes a follow-up. Rendering is Telegram HTML with all dynamic text escaped, kept under the message limit by dropping lower-value sections. X items scored without AI show only "Post by @handle on X" and the link, never the post text.
- `outbox.py`: modes disabled / dry run (mark previewed, no network) / live (test channel unless `TELEGRAM_CHANNEL=production`). Each attempt is recorded before the request. Outcomes: sent (message ID stored), retry (rate limit or no connection; up to `DELIVERY_MAX_ATTEMPTS`), failed, ambiguous (never retried automatically; `tftp alerts retry` after checking). A crash mid-send is recovered as ambiguous. A 429 ends the run. Pending alerts past the age limit are cancelled. Pause blocks channel delivery only.
- Admin notices (to Matt's chat, once each): budget cap reached, ambiguous or failed alerts, sources failing 3+ times.
- `telegram.py`: sendMessage only; the token never appears in errors or logs.

### Milestone 5 as built

- `tftp run` is the scheduled job: migrate (advisory lock), sync the registry, dispatch, process, queue and deliver alerts, admin notices, record the run, and the daily health report (once per UTC day at or after `HEALTH_REPORT_HOUR_UTC`). It exits 0 when individual sources fail; those go to admin notices and the report.
- `Dockerfile` (python:3.12-slim + uv, non-root, no baked secrets). CI builds the image and checks that it refuses to start without configuration.
- Railway config-as-code (`railway.json`) is deprecated for new services, so the Cron Schedule (`*/5 * * * *`) and Restart Policy (Never) are set in the dashboard (`docs/deploy.md`).
- Supabase: session pooler (IPv4, keeps session locks). The transaction pooler (port 6543) is rejected by config validation.
- Daily report: last run (flags a gap over 30 minutes), delivery mode, paid switches, sources enabled/failing/stale, 24 h item and lane counts, alerts, spend against caps, problems.
- The 8 live-tested free sources are enabled in `config/sources.yaml`; X accounts and searches stay disabled.

## 10. Manual setup by milestone

- M1: private GitHub repo `tftp-intelligence`; Supabase project and pooler connection string (or a local Docker Postgres for development first).
- M3: X developer app, bearer token, small credit balance, spending limit set, auto-recharge off. Anthropic API key and a monthly spend limit in the Claude Console.
- M4: Telegram bot via BotFather, private test channel, bot as admin, channel IDs; Matt's chat ID for admin alerts.
- M5: Supabase project (session pooler string); Railway project from the GitHub repo with Cron Schedule, Restart Policy Never and the variables in `docs/deploy.md`.

## Sources

- https://docs.x.com/x-api/getting-started/pricing
- https://docs.x.com/x-api/fundamentals/post-cap
- https://docs.x.com/developer-terms/more-on-restricted-use-cases
- https://data365.co/news/x-api-expansions-billing
- https://platform.claude.com/docs/en/about-claude/pricing
- https://docs.railway.com/cron-jobs
- https://supabase.com/docs/guides/platform/free-project-pausing
