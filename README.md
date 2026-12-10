# TFTP Intelligence Engine

A small, private editorial intelligence service for The Free Thought Project. It finds original, timely surveillance-related developments (starting with Flock Safety and Palantir), checks freshness and evidence, and sends useful leads to a private staff Telegram channel.

It is not a public news digest and never autopublishes. No news means no alert.

## Status

**Milestone 0 (plan) complete. Awaiting approval for Milestone 1.** There is no application code yet.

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

Python 3.12, uv, Pydantic Settings, Typer CLI, httpx, psycopg 3, plain SQL migrations, pytest, Ruff, GitHub Actions. PostgreSQL on Supabase. Railway cron for scheduling. Official X API, OpenAI API, Telegram Bot API, and free government APIs.

## Safety switches

Everything that costs money or sends messages is off by default. See [.env.example](.env.example).

| Variable | Default | Effect |
|---|---|---|
| `DRY_RUN` | `true` | Build alerts but never send them |
| `NOTIFICATIONS_ENABLED` | `false` | Master switch for Telegram delivery |
| `X_API_ENABLED` | `false` | Any X API call |
| `X_KEYWORD_SEARCH_ENABLED` | `false` | X recent search (main X cost risk) |
| `PAID_SEARCH_ENABLED` | `false` | OpenAI web search |
| `AI_ANALYSIS_ENABLED` | `false` | Any OpenAI call |
| `X_CONTENT_TO_AI_ENABLED` | `false` | Sending X post text to OpenAI |

## Setup (from Milestone 1)

1. Clone the private repo `tftp-intelligence`.
2. Install uv, then `uv sync`.
3. `cp .env.example .env` and fill in `DATABASE_URL`.
4. `uv run tftp migrate` then `uv run tftp sources sync`.
5. `uv run pytest` (tests never call paid APIs).

Planned CLI: `tftp config validate`, `migrate`, `sources sync|list|test`, `dispatch`, `run --tier`, `process`, `alerts preview|deliver`, `telegram test`, `health`, `usage`.

## Ownership

Matt owns project direction and receives operational health alerts. Jason coordinates story assignments. This project is separate from Veliose and the privacy product and must not integrate with them.
