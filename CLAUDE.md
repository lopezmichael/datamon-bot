# Datamon Bot

Discord bot for DigiLab, a multi-game Bandai TCG tournament platform (Digimon and Gundam are live; One Piece, Fusion World and Union Arena exist as catalogue-only rows). Coordinates ~200 admins across 6 continents. Handles role sync, slash commands, forum thread automation, and request resolution tracking.

**Companion repo:** `digilab-web` (the web app). This bot shares its Neon PostgreSQL database (read-only except for `admin_requests.status`), as the `datamon_bot` role with column-level grants (see below).

## Quick Start

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # Fill in all values
python bot.py
```

Requires **Python 3.13+** — `requirements.txt` pins `audioop-lts` (discord.py needs the `audioop` module 3.13 removed), whose `Requires-Python` is `>=3.13`, so `pip install` fails on 3.12. The docs said 3.12+ until 2026-08-24 and were wrong. Nothing pins the interpreter for deploy — nixpacks picks it — so CI tests 3.13 and 3.14 to bracket the range.

Env vars are required (the bot fails fast on missing values) except `DISCORD_GAME_ROLE_*`, `REPLY_API_KEY`, `DISCORD_REPLY_CHANNELS`, `DISCORD_POST_CHANNELS` and `PORT`.

## Project Structure

```
.github/workflows/  # CI: compile, import-check, tests
scripts/            # check_imports.py — loads every module the way boot does
bot.py              # Entry point, DatamonBot subclass, lifecycle
config.py           # Env vars, ROLE_MAP, FORUM_CHANNELS
db.py               # asyncpg pool, all query helpers, dead-connection retry
utils.py            # Webhook logging, LoopFailureAlerter, LoopWatchdog, thread tag helpers
resolve.py          # Closing a thread: shared by ✅ and approved closes
messages.py         # Message templates for forum thread responses (game-aware)
games.py            # Shared game cache on the bot: which games are live, what to call them
cogs/
  role_sync.py      # 5-min loop: DB roles -> Discord roles
  commands.py       # /admins, /roster, /scene, /requests, /mystats, /help
  reactions.py      # React-to-resolve on forum threads
  thread_watcher.py # Posts instructions + auto-tags New on forum threads
  archiver.py       # 1-hr loop: archives stale resolved threads
  nudge.py          # 24-hr loop: nudges stale unresolved threads (3 days)
  digest.py         # Weekly scene health digest (Mondays 09:00 UTC)
  replies.py        # Optional HTTP endpoint: posts replies and updates a person approved
```

## Key Conventions

- **Python 3.13+**, async throughout (discord.py + asyncpg)
- All config via environment variables loaded in `config.py` — never hardcode IDs or secrets
- Database queries live in `db.py` — cogs call helpers, not raw SQL
- **Never read `games.is_active` to decide behaviour.** It is a divergent second answer to
  "is this game live" and it is wrong today: Gundam is `FALSE` while carrying 16 active
  scenes, 11 admin role rows and 344 tournaments. Reading it cost the bot a digest that
  silently skipped Gundam and an `/admins game:gundam` that answered "Unknown game", and
  cost digilab-web three weeks of missing badge refreshes (see its
  `docs/references/multi-game-debt.md` and the `conventions.test.ts` ratchet). **A game is
  live here if it has active scene coverage** — `db.get_live_games`. Reading the column to
  DISPLAY a name is fine (`db.get_game_labels`); reading it to decide anything is not
- **Name no game in code.** Every game name in an outgoing message arrives as an argument
  from `games.short_name` via `bot.games` (see `games.py`). Adding game #3 must be a row in
  the database plus one optional env var, never a string edit. `tests/test_game_copy.py`
  pins that the templates contain no game name
- Anything user-facing that reports per-game data (`tournaments.game_id`, `players.game_id`,
  the `store_games` / `scene_games` junctions) must either scope to one game or say plainly
  that it is blending them. A blended total under a game-branded header is how `/scene
  austin` came to report 168 tournaments for a scene with zero Digimon activity
- **Never call `pool.fetch` / `fetchrow` / `execute` directly**, in `db.py` or anywhere else. Go through `_fetch` / `_fetchrow` / `_run`, which retry when Neon has dropped the pooled connection out from under us. Anything routed through `_run` must be safe to run more than once
- Bot is **read-only** on the database except for `UPDATE admin_requests SET status='resolved'`, enforced at the DB level. Since 2026-11-04 the `datamon_bot` role can SELECT **only the columns `db.py` reads** (14 tables), plus column-level UPDATE on `admin_requests(status, resolved_at, resolved_by)`. It has no table-level SELECT and no default privileges, and it cannot read the secret columns (`admin_users.password_hash`, `user_webhooks.url`, `api_keys.key_hash`, `team_invite_links.code`) or the auth tables (`session`, `account`, `verification`).
  It may also call one function, `request_filer_discord_id`. Closing a signed-in person's request
  needs that function's migration too (`2026-12-27-datamon-bot-notify-and-close.sql`): before it, the
  site's notification trigger ran as the bot, which cannot write notifications, and failed the UPDATE.
  **A query that reads a new column or table fails with `permission denied` until it is granted.** Before shipping one, add the `GRANT SELECT (col, ...) ON <table> TO datamon_bot` in a digilab-web migration and in the ROLE GRANTS block of both schema files there (`docs/references/schema.sql`, `db/schema.sql`), and get it applied to production. The grant set and why: digilab-web `db/migrations/2026-11-04-non-app-roles-no-secret-columns.sql`. digilab-web's `conventions.test.ts` refuses table-level or `ON ALL TABLES` grants to this role, and any write beyond that one UPDATE.
- Periodic loops report failures via `utils.LoopFailureAlerter`, not a hand-rolled flag. Construct it with a threshold matched to the loop's cadence: >1 for the 5-minute loops so a single blip stays quiet, 1 for hourly-and-slower where the next data point is far away
- **Every `tasks.loop` is started through `bot.watchdog.watch(loop, alerter, stale_after=...)`**, never `loop.start()`, and stopped with `bot.watchdog.unwatch(loop)`, never `loop.cancel()` (both ratcheted in `test_conventions.py`). role_sync's loop stopped around 2026-10-27 and nobody noticed for 3.5 weeks, because discord.ext.tasks ends a loop silently in ways no body code can report: an escaped exception stops it for good; a stray `CancelledError` stops it WITHOUT calling `.error` (and `failed()` stays False); a hung await looks "running"; and a body re-raising a transient error is retried with backoff forever (`TimeoutError` is an `OSError`, so it lands in `TRANSIENT_LOOP_EXCEPTIONS`). The watchdog checks every minute from outside: a loop whose task ended is reported with its exit reason and restarted (immediately, then 1 min doubling to 1 h; posts on the first death and once at the third), and one whose heartbeat is older than `stale_after` is reported once, with a recovery line, but not restarted. The watchdog's recovery lines say "ticking again", liveness only; whether a run succeeded is the loop's own alerter's to announce. The heartbeat is the alerter: `failed()`/`recovered()` stamp it, so a tick that deliberately does nothing must call `alerter.beat()` (the digest's non-Monday ticks) or it reads as hung. Set `stale_after` at a few times the real period
- A loop whose run can be safely cut short bounds it with `utils.run_bounded`, which raises `IterationTimeout` (a plain Exception, so the alerter sees it) rather than a `TimeoutError` the transient clause would swallow. role_sync does (10 min); loops that post messages do not
- A `time=` loop must not re-raise transient errors to discord.ext.tasks: it retries at the next SCHEDULED time, not after a backoff, so the weekly digest's Monday blip would have been "retried" on Tuesday and gated out. The digest sends every failure to its alerter instead
- A run that skips its work because a precondition failed (role_sync: guild not cached, members cache empty) raises, so the alerter reports it once and announces the recovery, rather than returning quietly every tick
- A list of problems a loop hits every tick until a human fixes them, while the run otherwise succeeds (role_sync: the changes Discord refuses with `Forbidden`), goes to #bot-log through `utils.ProblemSetAlert`, which posts when the list appears or changes and once when it clears, never per run. `log.warning` alone is invisible: Railway keeps a week of stdout
- `log_to_discord` posts with no mentions allowed (mentions still render, nobody is pinged); escape any user-chosen name you put in it with `escape_markdown(escape_mentions(...))`. The digest's `post_webhook` keeps the default, because pinging scene admins is its job
- Slash commands that query the DB must `defer()` before the first query — Discord rejects a first response after 3 seconds, and a Neon cold start can exceed that. `defer()` fixes the reply's visibility for the whole interaction, so it is only straightforward where every path shares one ephemerality
- Discord rate limits: role_sync adds 1-second delays between role changes
- The three **tier** roles (Platform/Regional/Scene) are the bot's to own — it is the only
  thing that grants them, so its reverse pass may remove them. The **per-game** roles
  (`DISCORD_GAME_ROLE_<GAMEID>`, optional) are NOT: Discord onboarding grants the same roles
  to members who self-select a game, so the bot grants them additively and never removes
  one. Keep them out of `DIGILAB_ROLE_IDS`
- Tier roles stay one flat namespace across games (role_sync grants the strongest role held
  in ANY game), so treat the Discord badge as cosmetic for authorization. `game_admin_roles`
  decides who may resolve what, per game — see `db.get_admin_access_for_user`
- **Approved replies and posts (`cogs/replies.py`) are the bot's only inbound surface**:
  `POST /replies` and `POST /posts` with a bearer key, off without `REPLY_API_KEY`. The bot
  cannot verify that a person approved the text, so the key's reach stays narrow: replies in the
  forums plus `DISCORD_REPLY_CHANNELS`, new posts only in `DISCORD_POST_CHANNELS` (one per
  channel per 24 hours), no mentions or DigiLab API keys in the text, a rate limit, a #bot-log
  line per post. Nothing in that cog may raise out of `cog_load`, which would stop the whole bot
  from booting
- A reply's only possible ping is `notify`: whoever wrote the message it answers. Never take the
  person to ping from the request. Posts from the site's form belong to a webhook, so there the
  person comes from the database function `request_filer_discord_id` (digilab-web
  `db/migrations/2026-12-27-datamon-bot-notify-and-close.sql`), never from a typed name; the bot
  cannot read the embed (no message content intent) or the `account` table
- **The bot's own ✅ closes nothing** (`reactions.py` ignores it). An approved close runs
  `resolve.resolve_thread`, the same steps as a person's ✅; change closing there, not in a cog.
  `approved_by` must be a super admin, and a request in `TERMINAL_STATUSES` is refused before
  anything is posted
- `messages.TEAM_REPLY_FOOTER` is load-bearing: nudge.py reads it to count an approved reply as
  activity while still ignoring the bot's automatic posts
- Logging goes to stdout via Python `logging` module; Railway captures stdout (short retention, ~1 week). Anything you'd need for a postmortem has to reach `#bot-log`, not just stdout

## Commands

| Command | Access | Description |
|---------|--------|-------------|
| `/admins [scene] [game]` | Public | View admins for a scene (default: grouped by game) |
| `/roster [scene] [game]` | Admin-only | Stores & tournament counts (unscoped blends games, and says so) |
| `/requests` | Admin-only | Open request summary, grouped by game (ephemeral) |
| `/mystats` | Admin-only | Personal resolution stats (ephemeral) |
| `/scene [scene] [game]` | Public | Scene info card (default: per-game breakdown) |
| `/help` | Public | Bot features (ephemeral) |

## Testing

No pytest, no CI. Two kinds of standalone test file, both stdlib only:

- **Pure-function tests** over the pieces whose output nobody sees for a week — the digest's
  rendering, embed fitting, admin-access levels, the game-aware copy layer.
- **`tests/test_conventions.py`** — mechanical guards for the rules above whose violation is
  *silent*: reading `games.is_active` for behaviour, a game name hardcoded in an emitted
  string, a direct `pool.fetch` bypassing the retry wrappers. It scans string literals via
  the AST rather than grepping source, so the comments that argue these rules don't trip it.
  **Every check is mutation-verified.** If you change one, break the thing it guards and
  confirm it fails before trusting it — a ratchet that can't fail reads as coverage.

Run them with **`tests/run.py`**, never a shell loop:

```bash
.venv/bin/python tests/run.py          # every test file, truthful exit code
.venv/bin/python scripts/check_imports.py   # every module imports (needs a full .env)
```

The loop this replaced — `for t in tests/*.py; do python "$t"; done` — **could not
fail**: a `for` loop exits with the status of its LAST command, so a failure in any
earlier file returned 0. `tests/run.py` aggregates, and also fails a file that exits
clean having asserted nothing.

`scripts/check_imports.py` is separate because several cogs are imported by
no test at all, so a module-level error in them reaches production as a Railway crash
loop. It needs real env vars (it loads the modules the way boot does), which is exactly
why it is not in `tests/`.

## CI

`.github/workflows/ci.yml` runs compile → imports → tests on PRs into `main` and
`develop`, and on pushes to `develop`. **Railway auto-deploys `main`, so the
`develop → main` PR is the only gate before production** — it needs branch protection
requiring the `test` check, or CI is advisory.

Everything else is verified manually against a live Discord server — see `NEXT_STEPS.md`.

## Deployment

Production runs on **Railway** (project `datamon-bot`, connected to the GitHub repo) — pushing to `main` auto-deploys. Logs via `railway logs` (CLI is linked in this repo). See `README.md` for details.
