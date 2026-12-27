# Datamon Bot — Design Document

**Date:** 2026-03-15
**Status:** Approved
**Scope:** Discord bot for DigiLab — role sync, slash commands, thread automation, welcome DMs
**Repo:** `datamon-bot` (standalone, separate from `digilab-app`)

---

## Context

DigiLab is a tournament tracking app for the Digimon TCG community. The DigiLab Discord server serves as the coordination hub for ~30 scene admins across 6 continents. v1.7.3 shipped all app-side prerequisites:

- **Per-action forum threads** — webhooks create a new thread per store request / data error (not one persistent thread per scene) *(superseded 2026-07-29 — see the request-flow note below)*
- **@mentions** — threads tag relevant scene admins and regional admins from `admin_user_scenes` + `admin_regions` tables
- **`discord_thread_id`** on `admin_requests` — enables bidirectional sync between app and Discord
- **`admin_regions`** table — country/state assignments for regional admins
- **`discord_resolve_thread()`** — app-side function that posts resolution message + adds Resolved tag (requires bot token)
- **`discord_send_welcome_dm()`** — app-side function that DMs credentials to new admins (requires bot token)

The bot completes the loop: Discord → App sync, role management, slash commands for scene admins, and thread lifecycle automation. It reads from the same Neon PostgreSQL database as the app.

---

## Architecture

```
┌─────────────┐    webhooks (HTTP POST)    ┌──────────────────┐
│  digilab-app │ ───────────────────────── │  Discord Server  │
│  (R Shiny)   │                            │                  │
│              │    bot token REST API      │  #feature-reqs   │
│              │ ───────────────────────── │  #scene-requests │
└──────┬───────┘                            │  #bug-reports    │
       │                                    └────────┬─────────┘
       │  shared                                     │
       │  Neon DB                                    │ gateway
       │                                             │ events
       ▼                                             ▼
┌──────────────┐                           ┌─────────────────┐
│   Neon       │ ◄──────────────────────── │  datamon-bot    │
│  PostgreSQL  │     read/write            │  (discord.py)   │
└──────────────┘                           └─────────────────┘
```

- **App → Discord**: Webhooks (fire-and-forget, no bot needed) + bot token REST calls for DMs/tag updates
- **Discord → App**: Bot listens to gateway events, writes to shared DB
- **Shared state**: Both app and bot connect to the same Neon PostgreSQL database

---

## Tech Stack

| Component | Technology | Rationale |
|-----------|-----------|-----------|
| Runtime | Python 3.12+ | discord.py ecosystem, easy deployment |
| Discord lib | discord.py 2.x | Mature, well-documented, async-native |
| Database | asyncpg → Neon PostgreSQL | Async Postgres driver, same DB as app |
| Hosting | Railway (Hobby) | Auto-deploy from GitHub `main`, no server to manage |
| Process mgr | Railway | Auto-restart, stdout log capture |
| Config | `.env` + python-dotenv | Same pattern as digilab-app |

---

## Discord Server Reference

Full server structure documented in `digilab-app/docs/plans/2026-02-26-discord-server-design.md`. Key channels the bot interacts with:

| Channel | Type | Bot Interaction |
|---------|------|----------------|
| `#admin-digest` | Text | Weekly scene-health digest (webhook post; the web app's daily request digest shares the channel) |
| `#scene-requests` | Forum | Tag updates on onboarding, status tag stripping, stale nudges |
| `#bug-reports` | Forum | Tag updates on fix, status tag stripping, stale nudges |
| `#feature-requests` | Forum | Tag updates on ship, status tag stripping |
| DMs | Direct Message | Welcome DM delivery |

### Request flow

*(Updated 2026-07-29 — the web app's Phase 2 deploy changed where two request types go.)*

Data errors and store requests no longer create Discord threads at all. They are worked in the
web admin UI and surfaced once a day as a `#admin-digest` summary posted by the web app, with
admins pinged only on items older than 72 hours. The bot has no part in that path: the digest
channel is a text channel and isn't in `FORUM_CHANNELS`, so every listener ignores it.

Scene requests and bug reports thread exactly as before, into `#scene-requests` and
`#bug-reports`. `#scene-coordination` was retired once its legacy threads drained (2026-07-29):
the bot no longer references it, and the weekly health digest moved to `#admin-digest`.

Startup check: the bot verifies every channel and tag ID in `FORUM_CHANNELS` against the live
guild once at boot, logging mismatches and posting them to `#bot-log`. It is non-fatal, and it
covers the web app's tag IDs transitively, since those are copied from the bot's.

---

## Database Contract

The bot shares Neon PostgreSQL with digilab-app. **Read-heavy, minimal writes.** The bot never modifies core app data (players, tournaments, results, ratings).

### Tables the Bot Reads

```sql
-- Admin users: role, discord ID, active status
SELECT user_id, username, discord_user_id, role, is_active
FROM admin_users;

-- Scene assignments (direct)
SELECT user_id, scene_id, is_primary
FROM admin_user_scenes;

-- Regional assignments
SELECT user_id, country, state_region
FROM admin_regions;

-- Scenes: for /scene command, roster lookups
SELECT scene_id, slug, display_name, country, state_region, continent, is_active
FROM scenes;

-- Stores: for /scene command detail
SELECT store_id, name, scene_id, is_active
FROM stores;

-- Admin requests: for react-to-resolve lookups
SELECT id, request_type, status, discord_thread_id, resolved_at, resolved_by
FROM admin_requests;
```

### Tables the Bot Writes

```sql
-- Update request status when resolved via Discord reaction
UPDATE admin_requests
SET status = 'resolved', resolved_at = NOW(), resolved_by = $1
WHERE discord_thread_id = $2 AND status = 'pending';
```

That's it. The bot's only write is resolving requests via reaction. All other state changes flow through the app.

---

## Bot Permissions (Intents & Scopes)

### Gateway Intents
- `GUILDS` — role/channel metadata
- `GUILD_MEMBERS` — role sync (privileged intent, must be enabled in Developer Portal)
- `GUILD_MESSAGE_REACTIONS` — react-to-resolve
- `MESSAGE_CONTENT` — not needed (slash commands only, no message parsing)

### OAuth2 Scopes
- `bot` — standard bot presence
- `applications.commands` — slash commands

### Bot Permissions (integer)
- Manage Roles — role sync
- Send Messages — thread resolution messages, welcome DMs
- Manage Threads — archive/unarchive, tag updates
- Read Message History — reaction context, repeat and once-a-day checks for approved text
- Use Slash Commands — implicit with `applications.commands` scope

---

## Features

### 1. Role Sync

**Purpose:** Keep Discord roles in sync with app-level admin roles.

**Roles to sync:**
| App Role | Discord Role | Color |
|----------|-------------|-------|
| `super_admin` | `Platform Admin` | Red |
| `regional_admin` | `Regional Admin` | Gold |
| `scene_admin` | `Scene Admin` | Green |

**Sync trigger:** Periodic poll every 5 minutes (cron-style with `discord.ext.tasks`).

**Logic:**
```
For each admin_user where is_active = TRUE and discord_user_id IS NOT NULL:
  1. Fetch Discord member by user ID
  2. Determine expected role from admin_users.role
  3. If member doesn't have expected role → add it
  4. If member has a DigiLab role they shouldn't → remove it

For each Discord member with a DigiLab role:
  1. Look up in admin_users by discord_user_id
  2. If not found or is_active = FALSE → remove all DigiLab roles
```

**Edge cases:**
- Bot's role must be ABOVE managed roles in Discord hierarchy
- If member left the server, skip silently
- Rate limit: Discord allows 10 role changes/10s per guild — batch with 1s delays

### 2. Slash Commands

All commands are guild-only (no DM usage).

#### `/admins [scene] [game]`
**Who can use:** Anyone
**Description:** Show admins for a scene. `game` is optional; with no game the
admins are grouped by the game each assignment belongs to, and the tier-3 global
fallback gets its own block.

```
/admins dallas-fort-worth

📋 Admins for Dallas-Fort Worth
  🟢 @mike — Scene Admin (primary)
  🟡 @sarah — Regional Admin (Texas)
```

**Implementation:**
- Query `admin_user_scenes` + `admin_regions` joined to `admin_users` and `scenes`
- Autocomplete on scene slug/display_name
- Show direct assignments + inherited regional coverage

#### `/roster [scene]`
**Who can use:** Scene Admin+
**Description:** Show stores and tournament summary for a scene.

```
/roster dallas-fort-worth

🏪 Dallas-Fort Worth — 4 stores, 23 tournaments
  Common Ground Games — 12 events
  Madness Games & Comics — 8 events
  More Fun Game Center — 2 events
  Collected Lubbock — 1 event
```

**Implementation:**
- Query `stores` + `tournaments` joined by scene
- Permission check: caller must be scene_admin for that scene, regional_admin covering it, or super_admin
- Autocomplete on scene slug

#### `/scene [scene]`
**Who can use:** Anyone
**Description:** Scene info card with link to app.

```
/scene dallas-fort-worth

🌎 Dallas-Fort Worth
  📍 Texas, United States
  🏪 4 active stores
  🏆 23 tournaments tracked
  👥 45 players
  🔗 https://app.digilab.cards/?scene=dallas-fort-worth
```

**Implementation:**
- Query `scenes`, `stores`, `tournaments`, `players` (via materialized views if available)
- Embed with scene color/branding
- Deep link to app with `?scene=` parameter

#### `/help`
**Who can use:** Anyone
**Description:** Bot info and command list.

### 3. React-to-Resolve

**Purpose:** Scene admins resolve requests directly from Discord by reacting to the thread's first message.

**Trigger:** ✅ reaction on the first message of a thread in any tracked forum channel
(`#scene-requests`, `#bug-reports`, `#feature-requests`).

**Flow:**
```
1. User reacts ✅ on first message in a thread
2. Bot checks: is this thread in a tracked forum channel?
3. Bot checks: does this thread have a matching admin_requests.discord_thread_id?
4. Bot checks: is the reactor a Scene Admin+ for the relevant scene?
5. If all pass:
   a. UPDATE admin_requests SET status = 'resolved', resolved_by = reactor_username, resolved_at = NOW()
   b. Add the channel's completion tag to the thread (Resolved/Onboarded/Fixed/Shipped)
   c. Post confirmation: "✅ Resolved by @user"
6. If permission check fails: DM the user explaining they need scene admin access
```

**Edge cases:**
- Ignore reactions on non-first messages
- Ignore reactions in channels outside `FORUM_CHANNELS`
- Ignore if request already resolved (idempotent)
- Remove reaction if unauthorized (feedback that it didn't work)

### 4. Auto-Archive Stale Threads

**Purpose:** Keep forum channels clean by archiving resolved threads.

**Logic:**
- Every hour, scan all tracked forum channels
- If thread has a completion tag (Resolved/Onboarded/Fixed/Shipped) AND last message is >48 hours old → archive
- If thread has a terminal tag (Won't Fix/Not Planned/On Hold) AND last message is >1 week old → archive
- Don't archive threads without a completion tag (they may be waiting on action)
- Skip pinned threads

**Implementation:** `discord.ext.tasks` loop, PATCH channel with `archived: true`.

### 5a. Stale Thread Nudges

**Purpose:** Prevent requests from falling through the cracks across time zones.

**Logic:**
- Every 24 hours, scan `#bug-reports` and `#scene-requests` for threads with no activity in 3+ days
- Skip threads with any completion/resolve tag
- Post a reminder and re-ping the relevant scene admins (or super admins as fallback)
- The nudge message itself resets the inactivity clock, so the next nudge won't fire for another 3 days
- Feature requests are excluded (they're reviewed on a slower cadence)

### 5b. Weekly Scene Health Digest

**Purpose:** Surface scenes that need attention before problems compound.

**Logic:**
- Runs every Monday at 09:00 UTC
- Queries for: dormant scenes (no tournaments in 60+ days), scenes with no assigned admin, stores deactivated in the past week
- If nothing to report, skips the post entirely
- Posts the digest to `#admin-digest` via webhook (single message, mentions included)
- Follow-up message mentions only the admins relevant to each flagged scene (not everyone)

### 5. Welcome DM Delivery

**Purpose:** Deliver admin credentials to new scene admins via DM instead of manual copy-paste.

**This is already implemented app-side** in `discord_send_welcome_dm()` which uses the bot token. The bot just needs to be running with a valid token for this to work — no bot-side code needed beyond being online.

The app calls the Discord REST API directly with the bot token. The bot process doesn't intercept or handle these DMs.

**Fallback:** If DM delivery fails (user has DMs disabled), the app shows a copy-paste panel with the credentials.

---

## Project Structure

```
datamon-bot/
├── bot.py                  # Entry point — bot startup, extension loading
├── cogs/
│   ├── role_sync.py        # Periodic role sync task
│   ├── commands.py         # Slash commands (/admins, /roster, /requests, /mystats, /scene, /help)
│   ├── reactions.py        # React-to-resolve handler
│   ├── thread_watcher.py   # Post instructions + auto-tag New on forum threads
│   ├── archiver.py         # Auto-archive stale threads
│   ├── nudge.py            # Stale thread nudges (3-day threshold)
│   ├── replies.py          # Optional endpoint for approved replies and posts
│   └── digest.py           # Weekly scene health digest (Mondays 09:00 UTC)
├── db.py                   # asyncpg connection pool, query helpers
├── config.py               # Environment variable loading, constants
├── messages.py             # Message templates for forum thread responses
├── utils.py                # Shared utilities (webhook logging)
├── requirements.txt        # discord.py, asyncpg, python-dotenv
├── .env.example            # Template for required env vars
└── README.md               # Setup, deployment, commands reference
```

---

## Environment Variables

See `.env.example` for the full list with comments. Key groups:

- **Discord Bot** — `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_ID`
- **Role IDs** — `DISCORD_ROLE_PLATFORM_ADMIN`, `DISCORD_ROLE_REGIONAL_ADMIN`, `DISCORD_ROLE_SCENE_ADMIN`
- **Channel IDs** — `DISCORD_CHANNEL_SCENE_REQUESTS`, `DISCORD_CHANNEL_BUG_REPORTS`, `DISCORD_CHANNEL_FEATURE_REQUESTS`
- **Forum Tag IDs** — Resolve tags (Resolved, Onboarded, Fixed, Shipped), status tags (New, Under Review, Confirmed, Planned, Needs More Info, Needs Admin), terminal tags (Won't Fix, Not Planned, On Hold)
- **Webhook** — `DISCORD_WEBHOOK_BOT_LOG`
- **Approved replies and posts** (optional) — `REPLY_API_KEY`, `DISCORD_REPLY_CHANNELS`, `DISCORD_POST_CHANNELS`
- **Database** — `NEON_HOST`, `NEON_DATABASE`, `NEON_USER`, `NEON_PASSWORD`

---

## Deployment

*(Updated 2026-07-28 — the original DigitalOcean/systemd design was superseded before it was
ever used; production has been Railway.)*

Railway project `datamon-bot` (service `datamon-bot`, environment `production`), connected to
the `lopezmichael/datamon-bot` GitHub repo. Pushing to `main` builds and deploys automatically.
Env vars live in the Railway dashboard, mirroring `.env.example`. Logs: `railway logs`
(stdout capture, roughly 1-week retention).

---

## Implementation Order

| Phase | Feature | Estimated Effort |
|-------|---------|-----------------|
| 1 | Scaffolding: bot.py, config, db pool, cog loading | Small |
| 2 | Slash commands: /admins, /roster, /scene, /help | Medium |
| 3 | Role sync (periodic task) | Medium |
| 4 | React-to-resolve | Medium |
| 5 | Auto-archive stale threads | Small |
| 6 | Deploy (shipped on Railway) | Small |

Phase 1–2 first for immediate utility. Phase 3–4 for automation. Phase 5–6 for production.

---

## What the Bot Does NOT Do

- **No message parsing** — all interaction via slash commands and reactions
- **No tournament data modification** — read-only for players/tournaments/results
- **No rating calculations** — that's app-side only
- **No webhook sending** — the app handles all webhooks; the bot handles gateway events
- **No web dashboard** — the only HTTP routes are the optional `POST /replies` and `POST /posts` (`cogs/replies.py`)
- **No Carl-bot replacement** — Carl-bot continues to handle welcome messages and auto-moderation; the bot handles DigiLab-specific features only

---

## Monitoring

- **Railway**: `railway status` / `railway logs`; auto-restart on crash
- **Logging**: Python `logging` module → stdout → Railway log capture (~1-week retention)
- **Health check**: Bot sets a custom status ("Watching N scenes") updated every 5 minutes alongside role sync
- **Error tracking**: Log errors to a `#bot-log` channel in the OPS category (simple webhook, not Sentry)

### Loop failure alerting *(revised 2026-08-10)*

Each periodic loop owns a `utils.LoopFailureAlerter`. The original design was a per-cog boolean
that alerted on the first failed run and reset on the first successful one, which had two faults
that only showed up under a real fault:

- **It reset on any success, so a flapping dependency re-alerted every cycle.** An intermittent
  database connection produced fail → recover → fail, and each recovery re-armed the alert. One
  cause, four warnings in an evening.
- **The alert carried nothing.** "Check `railway logs`" is a pointer to a store with about a
  week of retention, so an overnight flap can outlive the only record of why it happened.

Now: alert after N *consecutive* failures, carry the exception text, and announce recovery.
N is chosen per cadence — above 1 for the 5-minute loops, where one blip that heals on the next
tick is noise; exactly 1 for hourly-and-slower loops, where waiting for a second data point
means an hour or a week of silence.

**Known trade-off:** a slow flap that never fails twice in a row on a fast loop now produces no
Discord alert at all. `log.exception` still records every occurrence. If that gap ever matters,
the fix is failures-per-rolling-window rather than a consecutive count.

### Database connection handling *(added 2026-08-10)*

Neon closes connections that have sat idle and the socket goes half-open, so asyncpg's pool sees
`is_closed() == False`, hands the connection out, and only the query discovers the corpse
(`ConnectionResetError` → `ConnectionDoesNotExistError`). asyncpg has no pool-level liveness
check — `setup=` converts a query failure into an acquire failure, and a custom `connection_class`
cannot help because recovery requires going back to the pool for a *different* connection. So the
retry lives in `db.py`, wrapping each pool call.

Two constraints worth preserving:

- **The retry tuple is deliberately narrow.** `asyncpg.InterfaceError` is a different family —
  "pool is closing", wrong argument count, "another operation is in progress" — all permanent for
  the call in question. Retrying them delays the real error and files it in the logs under the
  wrong cause.
- **Do not lower `command_timeout` toward Discord's 3-second interaction budget.** It exists to
  bound a blackholed connection, where no exception is ever raised and the retry cannot fire.
  Measured worst case across all helpers is ~1.0s (`get_active_admins`), and the 5-minute loops
  have no deadline at all — tightening it would kill them spuriously. Deferring is what protects
  the interaction budget.

`max_inactive_connection_lifetime` is deliberately left at asyncpg's default. Setting it below
the loop interval looks like prevention but measures as a loss: the idle sweep does not honour
`min_size`, so the pool drains to zero and every tick pays a fresh TCP+TLS+SCRAM handshake.
Connections to the `-pooler` endpoint were measured alive at 420s idle, so it prevents nothing.
