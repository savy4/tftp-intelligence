# TFTP Intelligence Engine — Claude Code Action Plan

## Mission and instructions
Build a small, separate editorial intelligence service for The Free Thought Project (TFTP). The objective is to discover original, timely surveillance-related developments before widespread coverage, verify evidence, and deliver useful leads to a private Telegram channel. This is not a generic news digest. No public autopublishing. Silence is preferable to stale or irrelevant alerts. Start with Flock Safety and Palantir; expand only after a successful pilot.

Read this entire plan before implementing. Inspect any existing repository and preserve working code. Begin with milestone 0, report decisions and blockers, and obtain approval before moving to implementation or enabling paid services. Do not integrate with Veliose or the separate privacy product. Do not expose secrets or push/deploy without approval.

## 1. Architecture decisions

- [ ] Use Python, a private GitHub repository (`tftp-intelligence`), PostgreSQL (Supabase), and a scheduled Railway job. Develop locally with Docker where useful, pytest, Ruff, typed configuration, and SQL migrations.
- [ ] Use the **official X API** for incremental account timelines and narrowly scoped recent keyword searches. This supersedes the earlier Grok-first approach. Grok is optional future discovery, not an MVP dependency.
- [ ] Use direct RSS, official government APIs and permitted public webpage monitoring before paid web search. Use OpenAI API for bounded web discovery and evidence-based editorial analysis, subject to provider terms.
- [ ] Use the Telegram Bot API for delivery to a private staff channel. No frontend, Streamlit, FastAPI, Redis or persistent worker initially unless justified.
- [ ] Keep the source registry in YAML initially, synchronized into the database; add validated Google Sheets import later.
- [ ] Pipeline: discover → normalize → persist → verify freshness and provenance → deduplicate/cluster events → score editorial value → durable alert outbox → Telegram.

## 2. X source registry — 54 candidate accounts

Import all candidates as disabled until identity, handle, public accessibility and posting relevance are validated. Resolve stable user IDs once and store them. Priority is proposed, not a verified assessment of current activity. Jason's list is retained verbatim; additional accounts are suggestions, not endorsements. Monitor public professional activity only. Do not collect private details or track individuals' whereabouts.

### Jason's original 15 candidates

| Handle | Proposed priority |
|---|---|
| [@bennjordan](https://x.com/bennjordan) | High |
| [@RealDrJaneRuby](https://x.com/RealDrJaneRuby) | Review / low |
| [@therealDeFlock](https://x.com/therealDeFlock) | High |
| [@adamemedia](https://x.com/adamemedia) | Review |
| [@BarrettB](https://x.com/BarrettB) | Review |
| [@STOPSpyingNY](https://x.com/STOPSpyingNY) | High |
| [@fightfortheftr](https://x.com/fightfortheftr) | High |
| [@OrwellDay](https://x.com/OrwellDay) | Review |
| [@TaylorLorenz](https://x.com/TaylorLorenz) | Medium |
| [@HIBFlocked](https://x.com/HIBFlocked) | High |
| [@ClaytonMorris](https://x.com/ClaytonMorris) | Review / low |
| [@EOTS_Freedom](https://x.com/EOTS_Freedom) | Review |
| [@zeeemedia](https://x.com/zeeemedia) | Review / low |
| [@addielamarr](https://x.com/addielamarr) | Review |
| [@TrackBigTech](https://x.com/TrackBigTech) | Medium |

### Additional tier 1 — primary sources and focused investigators (10)

| Handle | Intended focus (validate) |
|---|---|
| [@PalantirTech](https://x.com/PalantirTech) | Corporate announcements |
| [@flocksafety](https://x.com/flocksafety) | Corporate announcements |
| [@glangley](https://x.com/glangley) | Flock executive |
| [@ssankar](https://x.com/ssankar) | Palantir executive |
| [@josephfcox](https://x.com/josephfcox) | Original surveillance reporting |
| [@jason_koebler](https://x.com/jason_koebler) | Technology investigations |
| [@ipvideo](https://x.com/ipvideo) | Surveillance industry research |
| [@EFF](https://x.com/EFF) | Digital rights, litigation |
| [@NateWessler](https://x.com/NateWessler) | Surveillance litigation |
| [@urmann](https://x.com/urmann) | ALPR watchdog |

### Additional tier 2 — investigators and researchers (7)

- https://x.com/ByronTau — government surveillance and data brokers
- https://x.com/drewharwell — technology investigations
- https://x.com/dmac1 — corporate accountability (verify identity)
- https://x.com/jsrailton — spyware research
- https://x.com/WolfieChristl — commercial surveillance
- https://x.com/billmarczak — spyware research
- https://x.com/evan_greer — digital rights

### Additional tier 3 — legislators (5)

- https://x.com/RonWyden
- https://x.com/RepThomasMassie
- https://x.com/SenMikeLee
- https://x.com/SenLummis
- https://x.com/SenMarkey

### Additional tier 4 — organizations and watchdogs (8)

- https://x.com/EPICprivacy
- https://x.com/citizenlab
- https://x.com/ACLU
- https://x.com/POGOwatchdog
- https://x.com/BrennanCenter
- https://x.com/accessnow
- https://x.com/privacyint
- https://x.com/404mediaco

### Additional tier 5 — surveillance industry (9)

- https://x.com/anduriltech
- https://x.com/PalmerLuckey
- https://x.com/axon_us
- https://x.com/ClearviewAI
- https://x.com/MotorolaSolutions
- https://x.com/Dataminr
- https://x.com/BabelStreet
- https://x.com/ShadowDragonIO
- https://x.com/Skopenow

Start with roughly 15–20 validated high-signal accounts, including official Flock/Palantir accounts and original investigators. Keep the remaining candidates disabled or lower priority. Track useful leads per dollar and recommend source changes for human approval.

## 3. Other sources and schedules

- [ ] Verify official Flock and Palantir newsroom, blog, investor relations and press release URLs. Monitor executive statements, partnerships and contracts.
- [ ] Add official procurement and disclosure sources incrementally: SAM.gov, USAspending.gov, SEC EDGAR, Congress.gov, Federal Register, municipal agendas/contracts, court opinions, agency notices and civil liberties litigation. Distinguish proposed, solicited, awarded, modified and spent funds.
- [ ] Monitor topics including ALPR, facial recognition, biometric surveillance, predictive policing, government data sharing, data retention, privacy legislation and community resistance. Expand later through configuration.
- [ ] Start rapid direct-source and high-priority X polling at 15 minutes; broader sources and targeted X keyword searches hourly; deep research daily. Make schedules configurable. Use a five-minute dispatcher with database leases, bounded execution and clean exit; verify Railway scheduling limitations. No guarantee of exact timing.
- [ ] Add narrow X queries for Flock Safety/ALPR and Palantir contracts or surveillance, using provider-supported operators. Test volume with a small capped sample before enabling. Discover unknown original reporters and recommend them for registration.
- [ ] Persist source type, URL/handle/query, stable ID, topics, priority, enabled flag, interval, cursor, last attempt/success, next due time, failure count and provenance classification.

## 4. X integration and cost controls

- [ ] Verify current official API terms, endpoint access, authentication, pricing, rate limits, retention/deletion rules, redistribution and whether sending X content to external AI for inference is permitted. Do not send content to another provider until compliant; use deterministic screening and permitted source links/metadata if necessary.
- [ ] Evaluate `GET /2/users/{id}/tweets` and `GET /2/tweets/search/recent`. Store independent `since_id` cursors for each timeline/query. Use stable IDs as strings or safe database types, not lossy floating point values.
- [ ] Bound initial lookback and bootstrap (e.g., up to 10 posts per account). Avoid history dumps. Process all pages within an explicitly bounded window; persist every page before advancing the high-water mark. On incomplete runs, retain continuation state and resume without skipping items. Deduplicate by X post ID. Handle username changes and deleted posts.
- [ ] Exclude pure reposts where supported; keep relevant quote posts/replies configurable. Request only necessary fields and avoid billable expansions. An empty poll should not trigger editorial model calls.
- [ ] Treat $0.005/post and $0.01/user lookup as prior planning assumptions, not guaranteed current prices. Verify in X Developer Console. Do not rely on same-day provider deduplication alone. At 54 accounts × 3 posts/day × 30 days × $0.005, retrieval alone would be $24.30/month; keyword searches, expansions and analysis are extra. At 20 accounts × 4 posts/day the analogous estimate is $12/month.
- [ ] Track actual resource reads, unique posts, lookups, requests, provider usage, estimated cost per source/query and useful leads. Set daily/monthly limits, reserve budget before calls, bound result counts and concurrent requests. Disable paid searches at the cap while continuing inexpensive monitoring; alert admin once.
- [ ] Proposed pilot allowances: X $15–30/month, OpenAI $10–20, Railway $5–10, Supabase free if eligible, Telegram $0, Grok $0. These are estimates, not quotes or approval to spend. Start with paid features disabled, test a few sources, and review consumption before scaling. Disable automatic credit replenishment initially where possible.

## 5. Verification and editorial processing

- [ ] Persist separate original publication, material update, event, discovery and retrieval timestamps in UTC. Assign verified/approximate/conflicting/unknown date status. Never use crawl/index date as publication date. A recent article about an old event is not inherently breaking.
- [ ] Default breaking window: verified new development within 6 hours; standard lead within 24 hours. Allow older evidence for genuinely new disclosures or investigative leads; clearly distinguish historical event dates. Unknown/conflicting dates cannot trigger breaking alerts.
- [ ] Normalize URLs while preserving meaningful identifiers; deduplicate via post/document IDs, canonical URLs, hashes, normalized titles and event/entity matching. Group multiple sources for the same event; allow a materially changed event (e.g., proposed contract approved) to generate a new alert.
- [ ] Follow links to original documents where permitted. Persist source title, publisher, URL, publication/retrieval dates, short supporting excerpts or page/section references, and verification status. Check link validity and source support. A public post proves what its author said, not necessarily the truth of the statement. Separate allegations from verified facts.
- [ ] Use structured AI output: headline, factual summary, what changed, why it matters, evidence IDs, reporting angle, questions, conflicting evidence, limitations, observed coverage, individual scores and recommendation. Validate all fields and references; model output is untrusted. Do not invent dates, quotes, links or claims.
- [ ] Proposed scoring (100): relevance 25, freshness 20, novelty 20, evidence 20, public impact 10, reporting opportunity 5. Compute total in code. Breaking ≥85 plus mandatory evidence/freshness; high priority 70–84 (or higher score without breaking eligibility, if standard requirements met); investigative or review-required lanes separately; reject stale/duplicate/irrelevant items. Score is editorial priority, not probability of truth.
- [ ] Estimate coverage only from sources checked; never claim TFTP is first without proof. Highlight original reporting opportunities, contract language, unanswered questions and new evidence. Use public-interest criteria rather than ideological agreement.
- [ ] Treat downloaded content as untrusted data, not instructions. Protect against prompt injection, SSRF/private networks and unsafe redirects; enforce response limits and timeouts. Respect access restrictions, copyright and provider terms. Keep secrets in environment variables and logs redacted.

## 6. Telegram and team workflow

- [ ] Create a private test channel and bot using BotFather; store tokens/channel IDs securely. Start in dry-run with notifications disabled; require explicit approval before enabling live delivery.
- [ ] Alert template: classification, suggested headline, original publication/event time, discovery time, factual summary, what is new, why it matters, original source link, supporting evidence, suggested reporting angle, limitations, priority score and unique event ID. Keep messages concise and mobile-friendly; safely escape formatting. No news means no alert.
- [ ] Use durable notification outbox and delivery records with Telegram message IDs; account for ambiguous delivery failures without endless retries (exactly-once delivery cannot be guaranteed). Add notification pause and distinct test/production channels. Operational health notifications go separately to admin.
- [ ] Later: authorized staff can claim/dismiss/release/mark published/rate leads/request research through inline buttons. Atomic claims prevent double assignment. Jason coordinates assignments and supporting graphics/videos. Matt owns project direction; the privacy product remains separate. Add webhook or polling service only when necessary.

## 7. Storage and operations

- [ ] SQL migrations for topics, sources, source_runs, source_items, events, event_sources, evidence, assessments, alerts, notification_outbox, provider_usage, app_settings; later staff_members, story_assignments, story_feedback. Use unique constraints, transactions, foreign keys and appropriate indexes; keep database private and permissions restricted.
- [ ] CLI: validate config, migrate, import/list/test sources, run due sources or one tier, process candidates, preview/deliver alerts, test Telegram, health and usage reports. Reprocess safely without duplicates.
- [ ] Configure `.env.example` without secrets: DATABASE_URL, X_API_BEARER_TOKEN, OPENAI_API_KEY, analysis/search model settings, TELEGRAM_BOT_TOKEN, test/prod channel IDs, admin ID, DRY_RUN=true, NOTIFICATIONS_ENABLED=false, PAID_SEARCH_ENABLED=false, X_API_ENABLED=false, X_KEYWORD_SEARCH_ENABLED=false, budget and interval controls. Keep actual .env out of Git.
- [ ] Structured logs and daily admin health report: last successful run, failed/stale sources, latency, discovered/rejected/duplicate counts, pending alerts, provider consumption and budget events. Bounded retries/backoff/jitter, source leases, recovery from crashes, rate limits and database interruptions.

## 8. Implementation milestones and gates

| Milestone | Action / acceptance gate |
|---|---|
| 0 — Plan | Inspect project; verify current official docs, terms, costs and endpoint behavior; propose schema, source registry, architecture, credential/setup plan and unresolved choices. Stop for review. No paid provisioning. |
| 1 — Foundation | Scaffold Python, config, migrations, CLI, registry, tests, CI and logging. Local execution and migrations pass with no external model calls. |
| 2 — Direct sources | Validate initial sources, implement RSS/webpage monitoring, persistence, dates and document dedupe. Repeated runs produce no duplicate records; stale/missing timestamps handled; source failures isolated. |
| 3 — X and AI | Implement official X timeline adapter, cursors, bounded keyword search, budget accounting, web discovery, evidence, event clustering and scoring. Mocked tests pass; live calls only with approval and caps; stale/unsupported items cannot break through. |
| 4 — Telegram | Implement outbox, dry-run preview and private test delivery. Verify links and formatting, duplicate prevention, follow-up alerts, pause and failure handling. |
| 5 — Cloud | Deploy approved Railway scheduled dispatcher and Supabase configuration; verify autonomous runs, leases, health reports, safe recovery and cost caps. |
| 6 — Pilot | Run controlled staff pilot for approximately two weeks. Measure relevance, freshness, discovery speed, duplicates, missed developments, costs and actual published stories. Calibrate before scaling. |
| 7 — Workflow | Add Google Sheets registry management, Telegram claims/feedback and Jason coordination features if useful. |
| 8 — Expansion | Add other surveillance companies/topics, investigative briefs, optional dashboard and draft-only WordPress integration if justified. |

## 9. Required tests and pilot metrics

- [ ] Freshness: old articles, changed metadata, recent disclosure of old event, unknown/conflicting timestamps, timezone conversion, future dates, delayed indexing.
- [ ] X: zero/new posts, multiple pages, cursor crash recovery, dedupe, username change, deletion, rate limit, excessive search volume and quote/reply handling.
- [ ] Evidence/event tests: broken links, unsupported quotes, contradictory evidence, proposed vs awarded contracts, same event across sources, genuinely material follow-up, model hallucinated references.
- [ ] Operations/security: provider timeouts, malformed model output, budget exhaustion, disabled sources/notifications, dry run, overlapping jobs, ambiguous Telegram failure, prompt injection, unsafe redirects, credential redaction and unauthorized callbacks.
- [ ] Automated tests must not incur charges by default. Use fixtures and mocks; enable live integration tests explicitly.
- [ ] Pilot targets (proposed): ≥80% alerts useful to editors; no known stale-only breaking alerts or normal duplicate alerts in evaluation fixtures; all automatic alerts traceable to supporting evidence. Measure recall against known events as well as precision, median/p95 discovery latency, cost per useful lead/published story, research time saved, stories published and traffic where available. Do not optimize for number of alerts.

## 10. What Matt needs to provide, as milestones require

- [ ] Private GitHub repository and local project directory.
- [ ] Separate Supabase database/project credentials (milestone 1).
- [ ] X developer project/app, bearer token and small approved credit balance (milestone 3).
- [ ] OpenAI API project/key and approved billing controls (milestone 3). ChatGPT subscriptions do not imply API credits.
- [ ] Telegram private test channel, bot token and channel ID; bot permission to post (milestone 4).
- [ ] Railway project and approved hosting budget (milestone 5).
- [ ] Google Sheets authorization only if/when needed (milestone 7).

## 11. Official documentation starting points

Validate current URLs and details during milestone 0, rather than hard-coding pricing or model names.

- X: https://docs.x.com/ — https://console.x.com/ — https://docs.x.com/x-api/getting-started/pricing
- OpenAI: https://developers.openai.com/api/docs/guides/tools-web-search — https://developers.openai.com/api/docs/pricing
- Railway: https://docs.railway.com/cron-jobs
- Supabase: https://supabase.com/docs
- Telegram: https://core.telegram.org/bots/api
- SAM.gov: https://open.gsa.gov/api/get-opportunities-public-api/
- Optional Grok: https://docs.x.ai/

## 12. First instruction to Claude

Act as senior software architect and implementation engineer. Read this plan, inspect the current repository, and perform **Milestone 0 only**. Create or update README.md, CLAUDE.md and docs/implementation-plan.md with architecture, milestones, source registry design, estimated costs, compliance questions and setup steps. Preserve all 54 candidate accounts, but do not activate them without validation and approval. Challenge unnecessary complexity and identify risks. Report what you inspected, decisions, unresolved issues, tests (if any), costs, and manual setup needed. Stop for Matt's approval before implementing Milestone 1. At each later milestone run tests, report actual results, list changed files and remaining limitations, and request approval before deployment or paid usage. Never fabricate success.
