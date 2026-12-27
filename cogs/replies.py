"""Approved replies and posts: a small HTTP endpoint for text a person signed off on.

The bot cannot check that approval. Whoever holds REPLY_API_KEY is trusted to
have it, so everything here limits what the key can do: two actions, a short list
of places for each, a rate limit, and a line in #bot-log for every post. Nothing in
the text pings anyone; a reply can notify one person, whoever wrote the message it
answers or filed it on the site's form.

    POST /replies                                  answer someone
    Authorization: Bearer <REPLY_API_KEY>
    {"channel_id": "<forum thread or text channel>",
     "message_id": "<message to answer>",
     "text": "...",
     "notify": false,
     "close": false,
     "approved_by": "<Discord ID of the super admin who approved the close>",
     "dry_run": false}

    POST /posts                                    start a new message
    {"channel_id": "<text channel>", "text": "...", "dry_run": false}

`message_id` is required in a text channel. In a forum thread it defaults to the
first post. New posts have their own route, so a reply that lost its `message_id`
is refused rather than turned into an announcement. Each route has its own channel list, and
a channel takes one new post per 24 hours. IDs are strings, because a snowflake
does not survive a JSON number in every client. `dry_run` runs every check,
changes nothing, and says who would be notified and what would be closed.

`close` does what an admin's ✅ on the first post does, after the reply is up: the
completion tag, the linked request, the confirmation. If the same reply is already
there, it is not posted again and the thread is only closed. A post from the site's
form belongs to a webhook, so `notify` opens the reply with a mention of the person
whose linked Discord account filed it, and is refused if there is none.
"""

import asyncio
import hmac
import logging
import re
import time
from collections import deque
from contextlib import contextmanager
from datetime import timedelta
from typing import NamedTuple

import aiohttp
import asyncpg
import discord
from aiohttp import web
from discord.ext import commands

import config
import db
from messages import is_team_reply, team_reply
from resolve import resolve_thread
from utils import describe_exception, log_to_discord

log = logging.getLogger(__name__)

MIN_KEY_CHARS = 32
MAX_MESSAGE_CHARS = 2000
MAX_BODY_BYTES = 16 * 1024
# How far back to look for the same text before posting it again.
DUPLICATE_LOOKBACK = 50
# A channel takes one new post in this long. Replies are not counted.
POST_INTERVAL = timedelta(hours=24)
# Counts every request that reaches Discord, not just posts: a dry run or a
# refusal still spends calls on the token role sync depends on.
RATE_LIMIT_REQUESTS = 30
RATE_LIMIT_SECONDS = 600

# What a Discord call can raise. discord.py lets most connection errors through
# unwrapped, and TimeoutError is an OSError.
DISCORD_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError)

_SNOWFLAKE = re.compile(r"[1-9][0-9]{14,19}")
# DigiLab API keys start `dl_k_`. People ask for them in public channels, and an
# answer must never carry one. Backslashes are dropped before matching, because
# Discord renders `dl\_k\_` as the real thing.
_API_KEY = re.compile(r"dl_k_[\w-]", re.IGNORECASE)
# What `notify` puts in front of an answer to the site's form.
_FORM_MENTION = re.compile(r"^<@[0-9]+> ")


class Refused(Exception):
    """A request we will not carry out, with the status and reason to return."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def key_matches(header: str | None, key: str) -> bool:
    """Constant-time check of an `Authorization: Bearer` header."""
    scheme, _, given = (header or "").partition(" ")
    if not key or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(given.strip().encode("utf-8", "surrogateescape"), key.encode())


class Approved(NamedTuple):
    channel_id: int
    content: str  # the approved text with its footer
    dry_run: bool
    message_id: int | None
    notify: bool
    approved_by: int | None  # set exactly when the thread is to be closed


def _snowflake(body: dict, field: str) -> int | None:
    value = body.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not _SNOWFLAKE.fullmatch(value):
        raise Refused(400, f"{field} must be a Discord ID, as a string.")
    return int(value)


def _flag(body: dict, field: str) -> bool:
    value = body.get(field, False)
    if not isinstance(value, bool):
        raise Refused(400, f"{field} must be true or false.")
    return value


def parse_request(body: object, new_post: bool) -> Approved:
    """The checked request, or Refused."""
    if not isinstance(body, dict):
        raise Refused(400, "Body must be a JSON object.")

    fields = {"channel_id", "text", "dry_run"}
    if not new_post:
        fields |= {"message_id", "notify", "close", "approved_by"}
    unknown = body.keys() - fields
    if unknown:
        # A misspelt dry_run must not turn into a real post.
        raise Refused(400, f"Unknown fields: {sorted(unknown)!r}.")

    channel_id = _snowflake(body, "channel_id")
    if channel_id is None:
        raise Refused(400, "channel_id is required.")
    approved_by = _snowflake(body, "approved_by")
    if _flag(body, "close") != (approved_by is not None):
        raise Refused(400, "close and approved_by go together.")

    text = body.get("text")
    content = team_reply(text) if isinstance(text, str) else ""
    if not content:
        raise Refused(400, "text is required.")
    if len(content) > MAX_MESSAGE_CHARS:
        raise Refused(
            400, f"Text is {len(content)} characters with its footer; the limit is {MAX_MESSAGE_CHARS}."
        )
    if _API_KEY.search(content.replace("\\", "")):
        raise Refused(400, "Text looks like it contains a DigiLab API key.")

    return Approved(
        channel_id=channel_id,
        content=content,
        dry_run=_flag(body, "dry_run"),
        message_id=_snowflake(body, "message_id"),
        notify=_flag(body, "notify"),
        approved_by=approved_by,
    )


def _is_text_channel(channel, allowed: frozenset[int]) -> bool:
    return isinstance(channel, discord.TextChannel) and channel.id in allowed


@contextmanager
def _database_errors():
    """Turn a failed lookup into a refusal. Only for reads made before anything is posted."""
    try:
        yield
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        log.exception("Database lookup failed for an approved reply")
        raise Refused(
            503, f"Nothing was posted or closed, the database failed: {type(exc).__name__}"
        ) from None


def _describe_close(thread: discord.Thread, request) -> dict:
    """What a close would do, for the person approving it."""
    return {
        "tag": config.FORUM_CHANNELS[thread.parent_id]["label"],
        "request": request["id"] if request else None,
        "note": (
            "The request is marked resolved on the site, which tells whoever filed it if they were "
            "signed in."
            if request else
            "No site request is linked to this thread, so only the thread is closed. "
            "If it came from the site's form, its request stays open there."
        ),
    }


class Replies(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._runner: web.AppRunner | None = None
        # One request at a time, so two copies of the same text cannot both pass
        # the checks before either is posted.
        self._lock = asyncio.Lock()
        self._requests: deque[float] = deque()

    # -- lifecycle -----------------------------------------------------------

    async def cog_load(self) -> None:
        if not config.REPLY_API_KEY:
            log.info("Approved replies and posts are off (no REPLY_API_KEY)")
            return
        if len(config.REPLY_API_KEY) < MIN_KEY_CHARS:
            log.error(
                "Approved replies and posts are off: REPLY_API_KEY is under %d characters", MIN_KEY_CHARS
            )
            await log_to_discord(
                f"⚠️ **Approved replies and posts** are off: the key is shorter than {MIN_KEY_CHARS} characters."
            )
            return

        # An exception escaping cog_load stops the whole bot from booting, and
        # nothing here is worth that.
        try:
            await self._start_server()
        except Exception as exc:
            log.exception("Approved replies and posts failed to start")
            await self._stop_server()
            await log_to_discord(
                f"⚠️ **Approved replies and posts** failed to start: `{describe_exception(exc)}`"
            )

    async def cog_unload(self) -> None:
        await self._stop_server()

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY_BYTES)
        app.router.add_post("/replies", self.handle_reply)
        app.router.add_post("/posts", self.handle_post)
        return app

    async def _start_server(self) -> None:
        self._runner = web.AppRunner(self.build_app(), access_log=None, shutdown_timeout=5)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", config.REPLY_PORT).start()
        log.info(
            "Approved replies listening on port %d (%d forums, %d text channels; new posts in %d)",
            config.REPLY_PORT, len(config.FORUM_CHANNELS), len(config.REPLY_TEXT_CHANNELS),
            len(config.POST_CHANNELS),
        )

    async def _stop_server(self) -> None:
        runner, self._runner = self._runner, None
        if runner:
            await runner.cleanup()

    # -- the endpoints -------------------------------------------------------

    async def handle_reply(self, request: web.Request) -> web.Response:
        return await self._handle(request, new_post=False)

    async def handle_post(self, request: web.Request) -> web.Response:
        return await self._handle(request, new_post=True)

    async def _handle(self, request: web.Request, new_post: bool) -> web.Response:
        # Before anything else, so a stranger learns nothing from the answer.
        if not key_matches(request.headers.get("Authorization"), config.REPLY_API_KEY):
            return web.json_response({"error": "Unauthorized."}, status=401)

        try:
            try:
                body = await request.json()
            except (ValueError, LookupError, RecursionError):  # bad JSON, charset or nesting
                raise Refused(400, "Body must be valid JSON.") from None
            wanted = parse_request(body, new_post)
            async with self._lock:
                if not self.bot.is_ready():
                    raise Refused(503, "The bot is still connecting to Discord.")
                self._check_rate()
                channel = await self._get_channel(wanted.channel_id)
                if new_post:
                    result = await self._post(channel, wanted)
                else:
                    result = await self._reply(channel, wanted)
        except Refused as refusal:
            log.warning("Approved text refused: %s", refusal.reason)
            return web.json_response({"error": refusal.reason}, status=refusal.status)
        except DISCORD_ERRORS as exc:
            log.exception("Discord call failed for approved text")
            return web.json_response(
                {"error": f"Discord error, check the channel before retrying: {describe_exception(exc)}"},
                status=502,
            )
        return web.json_response(result)

    async def _reply(self, channel, wanted: Approved) -> dict:
        is_thread = isinstance(channel, discord.Thread)
        if is_thread:
            allowed = channel.parent_id in config.FORUM_CHANNELS
        else:
            allowed = _is_text_channel(channel, config.REPLY_TEXT_CHANNELS)
        if not allowed:
            raise Refused(403, "Replies are not allowed there.")
        if is_thread and channel.locked:
            raise Refused(409, "That thread is locked.")
        if wanted.message_id is None and not is_thread:
            raise Refused(400, "message_id is required outside a forum thread.")
        if wanted.approved_by and not is_thread:
            raise Refused(400, "Only a forum thread can be closed.")

        # A forum thread's first post has the thread's own ID.
        target_id = wanted.message_id or channel.id
        try:
            target = await channel.fetch_message(target_id)
        except discord.NotFound:
            if wanted.message_id:
                raise Refused(404, "No such message in that channel.") from None
            target = None  # the first post was deleted; the thread can still be answered

        if target and target.is_system():
            raise Refused(409, "Discord does not allow replies to that kind of message.")

        already = await self._find_duplicate(channel, wanted.content, target_id)
        if already and not wanted.approved_by:
            raise Refused(409, f"Already posted: {already.jump_url}")

        person = None
        if wanted.notify and not already:
            person = await self._person_to_notify(channel, target)
            if target.webhook_id:
                # A reply to a webhook reaches nobody, so the mention has to do it.
                content = f"{person.mention} {wanted.content}"
                if len(content) > MAX_MESSAGE_CHARS:
                    raise Refused(400, "Text is too long with the mention in front.")
                wanted = wanted._replace(content=content)
        request = None
        if wanted.approved_by:
            request = await self._check_close(channel, wanted.approved_by)

        if already:
            result = {"posted": False, "already_posted": already.jump_url}
        else:
            result = await self._send(channel, wanted, "Approved reply", target, person)
        if wanted.dry_run:
            return result | {
                "dry_run": True,
                "channel": channel.name,
                "replies_to": target.jump_url if target else None,
                "would_notify": f"{person.display_name} (@{person.name}, {person.id})" if person else None,
                "would_close": _describe_close(channel, request) if wanted.approved_by else None,
            }
        if wanted.approved_by:
            problem = await self._close(channel, request, wanted.approved_by)
            result |= {"closed": problem is None, "close_problem": problem}
        return result

    async def _person_to_notify(self, channel, target: discord.Message | None) -> discord.Member:
        """Who wrote or filed the message being answered, if a reply can reach them."""
        if target is None:
            raise Refused(409, "The first post was deleted, so there is nobody to notify.")
        person_id = target.author.id
        if target.webhook_id and target.id == channel.id:
            with _database_errors():
                person_id = await db.get_filer_discord_id(self.bot.pool, str(channel.id))
            if person_id is None:
                raise Refused(
                    409, "Nobody with a linked Discord account filed that. Send it without notify."
                )
        elif target.webhook_id or target.author.bot:
            raise Refused(409, "A bot posted that message. Send it without notify.")
        member = channel.guild.get_member(person_id)
        if member is None:
            try:
                member = await channel.guild.fetch_member(person_id)
            except discord.NotFound:
                raise Refused(409, "That person has left the server. Send it without notify.") from None
        return member

    async def _check_close(self, thread: discord.Thread, approved_by: int) -> asyncpg.Record | None:
        """The thread's linked request, None if it has none, or Refused."""
        with _database_errors():
            approvers = await db.get_super_admin_discord_ids(self.bot.pool)
            request = await db.get_request_by_thread(self.bot.pool, str(thread.id))
        if str(approved_by) not in approvers:
            raise Refused(403, "approved_by is not a super admin.")

        forum_config = config.FORUM_CHANNELS[thread.parent_id]
        if request:
            if request["status"] in db.TERMINAL_STATUSES:
                raise Refused(
                    409, f"Request #{request['id']} is already {request['status']}. Send it without close."
                )
        # A pending request under a resolve tag is a half-finished close, worth finishing.
        done = {forum_config.get("reject_tag")} | (set() if request else {forum_config["resolve_tag"]})
        if done & {t.id for t in thread.applied_tags}:
            raise Refused(409, "That thread is already closed. Send it without close.")
        return request

    async def _close(self, thread: discord.Thread, request, approved_by: int) -> str | None:
        """Close the thread. Returns what went wrong, or None.

        Never raises: the reply is already up, and an error status would read as
        though it were not.
        """
        try:
            if thread.archived:
                # An archived thread takes no tags or reactions.
                await thread.edit(archived=False)
            problem = await resolve_thread(
                self.bot, thread, config.FORUM_CHANNELS[thread.parent_id], request, approved_by,
                closed_by="the DigiLab team",
                logged_by=f"the DigiLab team, approved by <@{approved_by}>",
            )
        except Exception as exc:
            log.exception("Approved close failed for thread %s", thread.id)
            problem = f"May be partly closed, check the thread: {describe_exception(exc)}"
        if problem:
            await log_to_discord(f"⚠️ **Approved close** in {thread.mention}: {problem}")
            return problem

        # Only for looks, and the first post may be gone: the thread is closed either way.
        try:
            await thread.get_partial_message(thread.id).add_reaction("\u2705")
        except DISCORD_ERRORS:
            log.warning("Closed thread %s without a check mark", thread.id, exc_info=True)
        return None

    async def _post(self, channel, wanted: Approved) -> dict:
        if not _is_text_channel(channel, config.POST_CHANNELS):
            raise Refused(403, "New posts are not allowed there.")

        already = await self._find_duplicate(channel, wanted.content)
        if already:
            raise Refused(409, f"Already posted: {already.jump_url}")
        # Read from Discord rather than remembered, so a restart does not reset it.
        since = discord.utils.utcnow() - POST_INTERVAL
        async for message in channel.history(limit=None, after=since):
            if (
                message.author.id == self.bot.user.id
                and is_team_reply(message.content)
                and message.reference is None
            ):
                raise Refused(409, f"Already posted there in the last 24 hours: {message.jump_url}")

        return await self._send(channel, wanted, "Approved post")

    async def _find_duplicate(
        self, channel, content: str, target_id: int | None = None
    ) -> discord.Message | None:
        """Our own recent copy of this text, if there is one."""
        # is_ready() stays True through a full reconnect, while the server is not cached.
        me = channel.guild.me
        if me is None:
            raise Refused(503, "The bot is reconnecting. Try again shortly.")

        # Without this permission Discord returns an empty history, not an error,
        # and every check that reads it would pass.
        if not channel.permissions_for(me).read_message_history:
            raise Refused(403, "The bot cannot read that channel's history.")

        async for message in channel.history(limit=DUPLICATE_LOOKBACK):
            if message.author.id != self.bot.user.id:
                continue
            if content not in (message.content, _FORM_MENTION.sub("", message.content)):
                continue
            # The same answer to a different question is fine.
            answered = message.reference.message_id if message.reference else None
            # Our older thread replies name no message; they answered the first post.
            if target_id is None or (answered or channel.id) == target_id:
                return message
        return None

    async def _send(
        self,
        channel,
        wanted: Approved,
        label: str,
        target: discord.Message | None = None,
        person: discord.Member | None = None,
    ) -> dict:
        if wanted.dry_run:
            return {"posted": False, "dry_run": True, "channel": channel.name, "content": wanted.content}

        try:
            sent = await channel.send(
                wanted.content,
                reference=target,
                # The one person who may be pinged, whatever else the text mentions.
                mention_author=person is not None,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    replied_user=False,  # mention_author decides
                    users=[person] if person else False,
                ),
            )
        except DISCORD_ERRORS as exc:
            # The connection can drop after Discord took the message.
            await log_to_discord(
                f"⚠️ **{label}** may not have posted in {channel.mention}: "
                f"`{describe_exception(exc)}`"
            )
            raise
        log.info("%s: %s", label, sent.jump_url)
        notified = f", notifying {person.mention}" if person else ""
        await log_to_discord(f"💬 **{label}** posted in {channel.mention}{notified}: {sent.jump_url}")
        return {"posted": True, "message_id": str(sent.id), "url": sent.jump_url}

    def _check_rate(self) -> None:
        now = time.monotonic()
        while self._requests and now - self._requests[0] >= RATE_LIMIT_SECONDS:
            self._requests.popleft()
        if len(self._requests) >= RATE_LIMIT_REQUESTS:
            raise Refused(429, "Too many requests in the last few minutes.")
        self._requests.append(now)

    async def _get_channel(self, channel_id: int):
        """The channel or thread, before any check that we may write there."""
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        # Archived threads are never in the cache.
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.InvalidData):
            raise Refused(404, "No such channel or thread.") from None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Replies(bot))
