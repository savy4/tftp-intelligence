# TFTP Intelligence Engine

A small, private editorial intelligence service for The Free Thought Project. It finds original, timely surveillance-related developments (starting with Flock Safety and Palantir), checks freshness and evidence, and sends useful leads to a private staff Telegram channel.

It is not a public news digest and never autopublishes. No news means no alert.

## Status

**Milestone 3 (X and AI) merged.** Adds the official X API adapters (account timelines and capped keyword search), daily/monthly budget caps enforced before every paid call, Claude screening and structured assessment with evidence checks, event clustering with follow-up detection, and 100-point scoring with lanes. Everything paid is off by default and covered by mocked tests only; no live X or Claude API call has been made yet.

**Milestone 4 (Telegram) merged;** test message delivered to the private test channel. Assessed events in the alert lanes become alerts (one per event version, so follow-ups work and reprocessing never duplicates). A durable outbox delivers them to a private Telegram channel with every attempt recorded, ambiguous failures never auto-retried, a pause switch, expiry of stale alerts, and admin notices for budget hits, delivery problems and failing sources. Delivery is off by default; `NOTIFICATIONS_ENABLED=true` with `DRY_RUN=true` marks alerts as previewed without sending.

**Milestone 5 (cloud) merged and running on Railway in dry-run mode.** One scheduled job, `tftp run`, every 5 minutes on Railway against Supabase Postgres: migrate, sync sources, collect, process, deliver, admin notices, daily health report. The 8 live-tested free sources are enabled; X accounts stay disabled. Setup steps: [docs/deploy.md](docs/deploy.md).

- Original brief: [TFTP-Intelligence-Action-Plan.md](TFTP-Intelligence-Action-Plan.md)
- Reviewed plan, architecture, schema, costs and compliance notes: [docs/implementation-plan.md](docs/implementation-plan.md)
- Source registry (all 54 X candidates, disabled): [config/sources.yaml](config/sources.yaml)

## How it will work

One scheduled job runs every 5 minutes. It picks up sources that are due, fetches new items, stores them, checks dates and duplicates, screens and scores them, and sends qualifying alerts to Telegram.

```
discover -> normalize -> persist -> freshness/provenance -> dedupe/cluster
        -> deterministic screen -> AI screen -> structured assessment
        -> score (in code) -> alert outbox -> Telegram
```

## Stack (planned)

Python 3.12, uv, Pydantic Settings, Typer CLI, httpx, psycopg 3, plain SQL migrations, pytest, Ruff, GitHub Actions. PostgreSQL on Supabase. Railway cron for scheduling. Official X API, Anthropic Claude API, Telegram Bot API, and free government APIs.

## Safety switches

Everything that costs money or sends messages is off by default. See [.env.example](.env.example).

| Variable | Default | Effect |
|---|---|---|
| `DRY_RUN` | `true` | Build alerts but never send them |
| `NOTIFICATIONS_ENABLED` | `false` | Master switch for Telegram delivery |
| `X_API_ENABLED` | `false` | Any X API call |
| `X_KEYWORD_SEARCH_ENABLED` | `false` | X recent search (main X cost risk) |
| `PAID_SEARCH_ENABLED` | `false` | Claude web search |
| `AI_ANALYSIS_ENABLED` | `false` | Any Claude API call |
| `X_CONTENT_TO_AI_ENABLED` | `false` | Sending X post text to Claude |

## Local setup

1. Install [uv](https://docs.astral.sh/uv/) and Docker.
2. `uv sync`
3. `docker compose up -d` (Postgres 16 with `tftp_dev` and a disposable `tftp_test`)
4. `cp .env.example .env` and set `DATABASE_URL=postgresql://tftp:tftp@localhost:5432/tftp_dev`
5. `uv run tftp config validate`
6. `uv run tftp migrate` then `uv run tftp sources sync`
7. `uv run tftp sources list`, `uv run tftp dispatch`, `uv run tftp health`

Tests: `TEST_DATABASE_URL=postgresql://tftp:tftp@localhost:5432/tftp_test uv run pytest`. The test database is wiped on every DB test, so never point it at real data. Without `TEST_DATABASE_URL`, DB tests are skipped. Tests never call external APIs.

Lint: `uv run ruff check . && uv run ruff format --check .`

## CLI

| Command | What it does |
|---|---|
| `tftp config validate` | Check env settings, show safety switches, validate `config/sources.yaml` |
| `tftp migrate [--status]` | Apply (or list) pending SQL migrations |
| `tftp sources sync` | Upsert the YAML registry into the DB; keeps cursors and resolved IDs; retires removed sources |
| `tftp sources list [--enabled]` | Show sources and their status |
| `tftp sources test KEY` | Fetch and parse one source from the YAML (even if disabled) and print what it finds, with date confidence and freshness. Writes nothing. Refuses paid (X) sources |
| `tftp dispatch [--type T]` | One scheduler cycle: lease due sources, run adapters within the time budget, exit |
| `tftp run` | The scheduled job (what Railway runs): migrate, sync, dispatch, process, deliver, notices, daily report |
| `tftp health [--report]` | DB reachable, migrations current, source status; `--report` prints the daily admin report |
| `tftp process [--limit N]` | Screen, score and cluster new items into events (AI only if enabled and within budget). `dispatch` runs this after collecting |
| `tftp usage` | Paid API spend today and this month against the caps |
| `tftp x resolve-ids --yes` | One batched X user lookup (paid, about $0.01 per account) to store stable user IDs |

| `tftp alerts preview [--limit N] [--status S]` | Print alerts exactly as Telegram would receive them. Sends nothing |
| `tftp alerts deliver` | Queue and deliver alerts now (respects every safety switch). `dispatch` runs this too |
| `tftp alerts status` | Delivery mode, channel, pause state and alert counts |
| `tftp alerts pause` / `resume` | Stop or resume channel delivery (admin notices continue) |
| `tftp alerts retry ID` | Re-queue an ambiguous or failed alert after checking it never arrived |
| `tftp telegram test --to test\|production\|admin --yes` | Send one test message to check the bot token and chat ID |

## Ownership

Matt owns project direction and receives operational health alerts. Jason coordinates story assignments. This project is separate from Veliose and the privacy product and must not integrate with them.
