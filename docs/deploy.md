# Deploying to Supabase + Railway (Milestone 5)

The service is one short job that Railway starts every 5 minutes: `tftp run`. It
applies migrations, syncs `config/sources.yaml`, collects due sources, processes new
items, queues and delivers alerts, sends admin notices, and once a day sends the health
report. Then it exits. Nothing listens on a port.

Deploying needs Matt's approval. Live Telegram delivery (`NOTIFICATIONS_ENABLED=true`,
`DRY_RUN=false`) and every paid switch need separate approval.

## 1. Supabase (database)

1. Create a project at https://supabase.com/dashboard (the free plan is enough for the
   pilot). Save the database password in your password manager.
2. Open **Connect** and copy the **Session pooler** connection string. It looks like
   `postgresql://postgres.<ref>:<password>@aws-<n>-<region>.pooler.supabase.com:5432/postgres`.
   - Use the session pooler. Railway reaches Supabase over IPv4, and the direct
     connection is IPv6-only on the free plan.
   - Don't use the transaction pooler (port 6543). It drops the session locks the job
     relies on, and the config check rejects it.
   - Percent-encode special characters in the password.
3. You don't create any tables. The first run applies the migrations.
4. Nothing uses Supabase's Data API (the HTTPS API behind the project URL and anon key).
   Migration 013 turns on Row-Level Security for every table and revokes the `anon` and
   `authenticated` roles, so that API can't read or change anything. The app connects as
   the table owner, which RLS doesn't restrict. Optionally switch the Data API off under
   **Project Settings > Data API**. A new table needs `ENABLE ROW LEVEL SECURITY` in its
   migration; a test fails otherwise.

A free project pauses after about 7 days without activity. The 5-minute job keeps it
active, and the daily report flags any gap in runs.

## 2. Railway (scheduler)

1. Create a project at https://railway.com and choose **Deploy from GitHub repo**:
   `savy4/tftp-intelligence`, branch `main`. Railway builds the `Dockerfile`.
2. In the service's **Settings**:
   - **Cron Schedule**: `*/5 * * * *` (UTC; 5 minutes is Railway's minimum).
   - **Restart Policy**: Never. The job exits after each run. If a run is still going
     when the next one is due, Railway skips the new one.
   - Leave networking off. No public domain is needed.
3. In **Variables**, add the values below. Never commit them.

| Variable | Value |
|---|---|
| `DATABASE_URL` | Supabase session pooler string |
| `SEC_EDGAR_USER_AGENT` | `Matt Agorist contact@thefreethoughtproject.com` |
| `SAM_GOV_API_KEY` | from your `.env` |
| `TELEGRAM_BOT_TOKEN` | from your `.env` |
| `TELEGRAM_TEST_CHANNEL_ID` | from your `.env` |
| `TELEGRAM_ADMIN_CHAT_ID` | from your `.env` |
| `NOTIFICATIONS_ENABLED` | `true` (alerts are marked "previewed", nothing is sent while `DRY_RUN=true`) |
| `DRY_RUN` | `true` until live test-channel delivery is approved |

Every other setting has a safe default (see `.env.example`). The X, Claude and web
search switches stay `false`.

## 3. Check it

- Railway's cron runs list shows each run and its log. A healthy run prints a line like
  `leased=… ok=… failed=0` and an `alerts: … mode=dry_run` line.
- From a laptop with `DATABASE_URL` pointed at Supabase, `uv run tftp health --report`
  prints the same report the admin chat receives.
- Once `DRY_RUN=false` is approved, the daily report and admin notices go to Matt's
  chat, and alerts go to the test channel.

## Staff feedback (buttons and comments)

1. In Telegram, create a private group (e.g. "TFTP Intelligence Discussion"), then in the
   channel: Edit → Discussion → pick that group. Each post gets a Comment button.
2. Add the bot to the group and make it an admin (no extra permissions needed). This lets
   it read comments.
3. Find the group's chat ID (forward a group message to the bot and read `getUpdates`, or
   use the channel's linked chat ID). It starts with `-100`.
4. On Railway set `TELEGRAM_FEEDBACK_ENABLED=true` and `TELEGRAM_DISCUSSION_GROUP_ID`.
5. Optional: set `TELEGRAM_BOT_USERNAME` (no @) to add a "✏️ Suggest a fix" button. It
   opens the bot's private chat; what the person types next is saved as a suggestion on
   that alert. Only members of the delivery channel are accepted, and the bot's replies
   come on the next run (up to about 5 minutes).

Each run reads new taps and comments with `getUpdates`, so a tap registers within about
5 minutes and the button labels then show counts. The latest tap per person wins.
Alerts sent before feedback was on get buttons added automatically. Review it with
`tftp feedback list --days 7`.

## GDELT news search and Atlas of Surveillance

- `gdelt_api:gdelt_local_news` (in `config/sources.yaml`, disabled) searches GDELT's news
  index every 15 minutes with one request for all terms. New articles are fetched (10 per
  run) to read their own publication date; GDELT's crawl time is never used as one.
  Test with `tftp sources test gdelt_api:gdelt_local_news`, then set `enabled: true`.
- Atlas: set `ATLAS_ENABLED=true` (its CSV needs `ATLAS_MAX_MB`, default 25, above the
  usual 2 MB cap), run `tftp atlas refresh` once, then `tftp run` refreshes it weekly.
  Alerts about a place and a technology get a "📚 Atlas:" line. Reference only.

## Going live, step by step (each needs approval)

1. `DRY_RUN=false`: alerts go to the private **test** channel.
2. `TELEGRAM_PROD_CHANNEL_ID` + `TELEGRAM_CHANNEL=production`: alerts go to the staff
   channel.
3. Claude: `ANTHROPIC_API_KEY`, the `ANTHROPIC_*` model and price settings, budget caps,
   then `AI_ANALYSIS_ENABLED=true`.
4. X: bearer token and prices, run `tftp x resolve-ids --yes`, enable approved accounts. Optional: `tftp x names --yes` gives each account its X display name on the dashboard (about 1 cent per account)
   in `config/sources.yaml`, then `X_API_ENABLED=true`.

To pause the whole feed, an admin sets "Feed paused until" on the dashboard's Settings
page (`FEED_PAUSED_UNTIL`, e.g. `2026-12-26 06:00` in `ALERT_TIMEZONE`, `indefinitely`, or
`off`). Paused
runs fetch, score and send nothing and spend nothing; the X text purge and staff feedback
keep running, and a dated pause ends by itself. Saving `off` resumes it early.

To stop alerts at any time, run `tftp alerts pause`, or set `NOTIFICATIONS_ENABLED=false`
in Railway. To stop everything, remove the Cron
Schedule (this also stops the X text purge).

## Dashboard settings (store the job reads)

Each run loads the Railway variables first, then applies values saved from the staff
dashboard (table `settings_overrides`). A change takes effect on the next run, with no
redeploy. Every change is logged in `settings_history` and can be undone.

- Only settings listed in `src/tftp/overrides.py` (`TUNABLE`) can be changed this way.
  Secrets, the database URL and Telegram chat IDs stay in Railway only.
- Spend caps can be lowered freely, but never raised above their ceiling:
  `BUDGET_CEILING_*` if set, otherwise the cap's own Railway value.
- Claude models can be switched only to IDs listed in `ANTHROPIC_MODEL_CHOICES`.
- If a saved value stops being valid (say Railway lowers a ceiling), the run ignores it,
  uses the Railway value, and sends one admin notice.
- Until the web dashboard ships, the same store is reachable from the CLI:
  `tftp settings list`, `tftp settings set KEY VALUE --by NAME`,
  `tftp settings unset KEY --by NAME`, `tftp settings history`,
  `tftp settings undo ID --by NAME`.

## Staff dashboard (second Railway service)

The dashboard is the same image started with `tftp web`. It reads and writes the same
database. Deploying it needs Matt's go-ahead.

1. **BotFather**: open https://t.me/botfather?startapp, pick @tftp_intelligence_bot,
   choose **Login Widget**. Add the dashboard origin (e.g. `https://<name>.up.railway.app`)
   and the exact redirect URI (`https://<name>.up.railway.app/auth/callback`) under
   Allowed URLs. Copy the **Client ID** and **Client Secret**.
2. **Railway**: in the same project, **New → GitHub repo** → `savy4/tftp-intelligence`.
   In the new service's Settings:
   - **Custom Start Command**: `/app/.venv/bin/tftp web`
   - No cron schedule; Restart Policy **On Failure**.
   - **Networking → Generate Domain** (or add a custom domain).
   - Healthcheck path: `/healthz`.
3. **Variables** on the dashboard service (only these; it reads every other setting from
   the cron's last run, saved in `app_settings.cron_env`, which holds values and, for
   secrets, only whether they are set):
   - `DATABASE_URL`: `${{tftp-intelligence.DATABASE_URL}}` (Railway reference)
   - `TELEGRAM_ADMIN_CHAT_ID`: `${{tftp-intelligence.TELEGRAM_ADMIN_CHAT_ID}}` (Matt
     becomes the first admin)
   - `DASHBOARD_BASE_URL`: the https domain from step 2
   - `DASHBOARD_SESSION_SECRET`: 48 random characters
   - `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`: from step 1
   - Optional, only for the Test and X ID buttons: reference `X_API_BEARER_TOKEN`,
     `SAM_GOV_API_KEY`, `SEC_EDGAR_USER_AGENT`, `MUCKROCK_USERNAME`, `MUCKROCK_PASSWORD`
     the same way. Without them those buttons say what's missing.
4. Sign in at the domain with Telegram. Add staff on the **People** page by Telegram
   username; each person's numeric Telegram ID is bound at their first sign-in.

Security: sign-in uses Telegram's OpenID Connect (authorization code + PKCE; the ID token's
signature, issuer, audience, expiry and nonce are checked). Sessions are signed, HttpOnly,
Secure cookies; every form has a CSRF token; pages send a strict Content-Security-Policy
and `no-store`. Sign-ins, refused sign-ins and people changes are in the Change log.

## Sources and keywords from the dashboard

- **Sources page → a source**: switch on/off, check interval, priority, note, and its
  list settings (search terms, Legistar cities, USAspending recipients...). Edits are kept
  in `sources.overrides` and re-applied after the YAML sync on every run.
- **Add a source**: RSS feeds and web pages (any staff), X accounts (admins). New ones
  start off. RSS/web sources switch on only after the Test button found items within
  7 days. X accounts need the paid ID lookup (about one cent, inside the X budget).
- **Test**: fetches live through the same safe fetcher as the job (public addresses
  only, size and time limits) and shows titles, dates and freshness; nothing is stored.
- **Keywords**: company and topic phrase groups from `topics.yaml`, edited per group
  (`topic_overrides`). Clearing a group switches it off. The job's free keyword screen
  uses the edited lists on the next run.
- Everything lands in the Change log.
