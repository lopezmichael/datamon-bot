# Datamon Bot

Discord bot for [DigiLab](https://app.digilab.cards) — tournament tracking for Bandai TCGs (Digimon and Gundam today; the bot reads the live list from the database and names no game in code).

Handles role sync, slash commands, react-to-resolve, thread lifecycle automation, and new-thread instructions for the DigiLab Discord server.

## Prerequisites

- Python 3.13+ (`requirements.txt` pins `audioop-lts`, which needs 3.13; pip fails on 3.12)
- Discord bot token with **Server Members** privileged intent enabled
- Access to the shared Neon PostgreSQL database

## Local Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # Fill in all values
python bot.py
```

## Commands

| Command | Access | Description |
|---------|--------|-------------|
| `/admins [scene] [game]` | Anyone | View admins for a scene (default: grouped by game) |
| `/roster [scene]` | Scene Admin+ | View stores & tournaments |
| `/requests` | Scene Admin+ | Open request summary |
| `/mystats` | Scene Admin+ | Personal resolution stats |
| `/scene [scene]` | Anyone | View scene info and stats |
| `/help` | Anyone | Show bot commands and info |

## Features

- **Role Sync** (5 min loop) — Syncs Discord roles with DB admin roles. Adds/removes Platform Admin, Regional Admin, and Scene Admin roles. Logs changes to `#bot-log`.
- **React-to-Resolve** — React ✅ on a forum thread's first message to resolve the request. Enforces scene-level permissions. Adds the appropriate tag (Resolved/Onboarded/Fixed/Shipped) and strips status tags (New, Under Review, etc.).
- **Thread Watcher** — Posts channel-specific instructions, tags the super admins (who own `#scene-requests`, `#bug-reports` and `#feature-requests`; platform admins are game SMEs and are not paged), and auto-applies "New" tag when threads are created in tracked forum channels.
- **Auto-Archive** (1 hr loop) — Archives resolved threads after 48 hours of inactivity. Archives "Won't Fix", "Not Planned", and "On Hold" threads after 1 week.
- **Stale Nudges** (daily) — Reminds super admins about unresolved threads in `#bug-reports` and `#scene-requests` with no activity for 3+ days.
- **Scene Health Digest** (weekly, Mondays 09:00 UTC) — Posts to `#admin-digest` (via webhook) naming each scene only in the week it crosses a threshold — 30 and 90 days on a game with no tournaments, 60 days since its last tournament, 14 days with no admin — plus stores closed that week (from the web app's audit log). Everything else is a one-line Standing count linking to the admin Scenes page. Each line tags that scene's admins (scene → regional → super admins). Skips the post when nothing is new.
- **Approved Replies** (optional) — `POST /replies` with a bearer key posts a reply a person has approved, in a thread of the three forums or in answer to a message in a channel listed in `DISCORD_REPLY_CHANNELS`. It goes out as a Discord reply (to the thread's first post unless `message_id` says otherwise) and pings nobody unless `notify` is set, which notifies the author of that one message, or the person who filed it if it came from the site's form. `close` with `approved_by` also closes the thread the way ✅ does, credited to "the DigiLab team" with the approver named in `#bot-log`. A `dry_run` shows who would be notified and what would close. Every reply ends with "From the DigiLab team", is logged to `#bot-log`, and restarts the stale-nudge clock. Off unless `REPLY_API_KEY` is set; see `cogs/replies.py` for the request format.
- **Approved Posts** (optional) — `POST /posts`, same key, starts a new message in a channel listed in `DISCORD_POST_CHANNELS` (game updates, say). Same footer, no pings, same `#bot-log` line; one per channel per 24 hours.
- **Startup Config Check** — On boot, verifies every forum channel ID resolves to a real forum and every configured tag ID exists in that forum. Mismatches are logged and posted to `#bot-log`; the bot keeps running. Without it a wrong tag ID fails silently forever (threads never archive, nudges never stop). A healthy boot logs `Forum config OK — 3 channels, all tag IDs present`.
- **Connection Resilience** — Neon drops connections that have sat idle, and the socket goes half-open: the pool believes the connection is fine and hands it out, so only the next query discovers it is dead. Every query helper retries on that, and `command_timeout` bounds the case where a connection is blackholed rather than reset (no error is ever raised there, so retrying alone cannot help).
- **Loop Failure Alerts** — Each background loop reports to `#bot-log` through a shared alerter. It waits for N *consecutive* failures before speaking (2 for the 5-minute loops, 1 for hourly and slower), names the actual exception rather than saying "check the logs", and posts a ✅ when the loop recovers. The threshold is what stops a flapping dependency from re-alerting every cycle.

## Request Flow

Where each request type goes, as of the web app's Phase 2 deploy (2026-07-29):

| Request type | Where it lands | Bot's role |
|--------------|---------------|-----------|
| Data error | Web admin UI + daily `#admin-digest` post | None — that channel isn't a tracked forum |
| Store request | Web admin UI + daily `#admin-digest` post | None |
| Scene request | `#scene-requests` thread | Instructions, admin mentions, nudges, resolve, archive |
| Bug report | `#bug-reports` thread | Instructions, admin mentions, nudges, resolve, archive |
| Feature request | `#feature-requests` (manual posts for now) | Resolve, archive |

`#scene-coordination` was retired after its legacy threads drained — the bot no longer watches
it and the channel has been deleted from the server.

## Architecture

```
bot.py              Entry point, Bot subclass, lifecycle
config.py           Env var loading, constants, ROLE_MAP
db.py               asyncpg pool + query helpers + dead-connection retry
utils.py            Webhook logging, LoopFailureAlerter, thread tag helpers
resolve.py          Closing a thread, shared by ✅ and approved closes
messages.py         Message templates for forum threads
cogs/
  role_sync.py      Periodic role sync task
  commands.py       Slash commands (/admins, /roster, /requests, /mystats, /scene, /help)
  reactions.py      React-to-resolve handler
  thread_watcher.py Post instructions + auto-tag New on forum threads
  archiver.py       Auto-archive stale threads
  nudge.py          Stale thread nudges (3-day threshold)
  digest.py         Weekly scene health digest
  replies.py        Optional endpoint for approved replies and posts, and closing threads
```

## Deployment

Production runs on [Railway](https://railway.app) (project `datamon-bot`, service `datamon-bot`,
environment `production`), connected to the `lopezmichael/datamon-bot` GitHub repo — **pushing to
`main` auto-deploys**. There is no server to SSH into.

```bash
# One-time setup on a new machine
brew install railway
railway login
railway link          # pick the datamon-bot project/service

# Day to day
railway status        # deploy state
railway logs          # stdout logs (retention is short — about a week)
railway logs --lines 5000 | grep -i <term>
```

Environment variables are managed in the Railway dashboard (Variables tab), mirroring
`.env.example`.

To turn on approved replies: set `REPLY_API_KEY` and `DISCORD_REPLY_CHANNELS`, let it deploy, then
generate a domain (service Settings → Networking) and check its target port matches the port in the
"Approved replies listening" log line. Use the generated HTTP domain, never a TCP Proxy, and set no
healthcheck path (there is no GET route). To also allow new posts, set
`DISCORD_POST_CHANNELS`. To turn it all off, delete `REPLY_API_KEY`.

## Forum Channel Mapping

| Channel | ✅ Resolve Tag | Status Tags Stripped | Archive-after-1-week Tag |
|---------|---------------|---------------------|------------------------|
| `#scene-requests` | Onboarded | New, Needs More Info, Needs Admin | On Hold |
| `#bug-reports` | Fixed | New, Under Review, Confirmed | Won't Fix |
| `#feature-requests` | Shipped | New, Planned | Not Planned |
