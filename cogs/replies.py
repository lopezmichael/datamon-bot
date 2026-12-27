"""Approved replies and posts: a small HTTP endpoint for text a person signed off on.

The bot cannot check that approval. Whoever holds REPLY_API_KEY is trusted to
have it, so everything here limits what the key can do: two actions, a short list
of places for each, no pings, a rate limit, and a line in #bot-log for every post.

    POST /replies                                  answer someone
    Authorization: Bearer <REPLY_API_KEY>
    {"channel_id": "<forum thread or text channel>",
     "message_id": "<message to answer>",
     "text": "...",
     "dry_run": false}

    POST /posts                                    start a new message
    {"channel_id": "<text channel>", "text": "...", "dry_run": false}

`message_id` is optional in a forum thread and required in a text channel. New
posts have their own route, so a reply that lost its `message_id` is refused
rather than turned into an announcement. Each route has its own channel list, and
a channel takes one new post per 24 hours. IDs are strings, because a snowflake
does not survive a JSON number in every client. `dry_run` runs every check and
posts nothing.
"""

import asyncio
import hmac
import logging
import re
import time
from collections import deque
from datetime import timedelta

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

import config
from messages import is_team_reply, team_reply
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

_SNOWFLAKE = re.compile(r"[0-9]{15,20}")
# DigiLab API keys start `dl_k_`. People ask for them in public channels, and an
# answer must never carry one. Backslashes are dropped before matching, because
# Discord renders `dl\_k\_` as the real thing.
_API_KEY = re.compile(r"dl_k_[\w-]", re.IGNORECASE)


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


def parse_request(body: object, new_post: bool) -> tuple[int, int | None, str, bool]:
    """(channel_id, message_id, finished text, dry_run), or Refused."""
    if not isinstance(body, dict):
        raise Refused(400, "Body must be a JSON object.")

    fields = {"channel_id", "text", "dry_run"} | (set() if new_post else {"message_id"})
    unknown = body.keys() - fields
    if unknown:
        # A misspelt dry_run must not turn into a real post.
        raise Refused(400, f"Unknown fields: {sorted(unknown)!r}.")

    channel_id, message_id = body.get("channel_id"), body.get("message_id")
    if not isinstance(channel_id, str) or not _SNOWFLAKE.fullmatch(channel_id):
        raise Refused(400, "channel_id must be a Discord ID, as a string.")
    if message_id is not None and (
        not isinstance(message_id, str) or not _SNOWFLAKE.fullmatch(message_id)
    ):
        raise Refused(400, "message_id must be a Discord ID, as a string.")

    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise Refused(400, "dry_run must be true or false.")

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

    return int(channel_id), int(message_id) if message_id else None, content, dry_run


def _is_text_channel(channel, allowed: frozenset[int]) -> bool:
    return isinstance(channel, discord.TextChannel) and channel.id in allowed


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
            channel_id, message_id, content, dry_run = parse_request(body, new_post)
            async with self._lock:
                if not self.bot.is_ready():
                    raise Refused(503, "The bot is still connecting to Discord.")
                self._check_rate()
                channel = await self._get_channel(channel_id)
                if new_post:
                    result = await self._post(channel, content, dry_run)
                else:
                    result = await self._reply(channel, message_id, content, dry_run)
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

    async def _reply(
        self, channel, message_id: int | None, content: str, dry_run: bool
    ) -> dict:
        is_thread = isinstance(channel, discord.Thread)
        if is_thread:
            allowed = channel.parent_id in config.FORUM_CHANNELS
        else:
            allowed = _is_text_channel(channel, config.REPLY_TEXT_CHANNELS)
        if not allowed:
            raise Refused(403, "Replies are not allowed there.")
        if is_thread and channel.locked:
            raise Refused(409, "That thread is locked.")
        if message_id is None and not is_thread:
            raise Refused(400, "message_id is required outside a forum thread.")

        target = None
        if message_id is not None:
            try:
                target = await channel.fetch_message(message_id)
            except discord.NotFound:
                raise Refused(404, "No such message in that channel.") from None

        await self._refuse_duplicate(channel, content, message_id)
        return await self._send(channel, content, dry_run, "Approved reply", target)

    async def _post(self, channel, content: str, dry_run: bool) -> dict:
        if not _is_text_channel(channel, config.POST_CHANNELS):
            raise Refused(403, "New posts are not allowed there.")

        await self._refuse_duplicate(channel, content)
        # Read from Discord rather than remembered, so a restart does not reset it.
        since = discord.utils.utcnow() - POST_INTERVAL
        async for message in channel.history(limit=None, after=since):
            if (
                message.author.id == self.bot.user.id
                and is_team_reply(message.content)
                and message.reference is None
            ):
                raise Refused(409, f"Already posted there in the last 24 hours: {message.jump_url}")

        return await self._send(channel, content, dry_run, "Approved post")

    async def _refuse_duplicate(self, channel, content: str, message_id: int | None = None) -> None:
        # is_ready() stays True through a full reconnect, while the server is not cached.
        me = channel.guild.me
        if me is None:
            raise Refused(503, "The bot is reconnecting. Try again shortly.")

        # Without this permission Discord returns an empty history, not an error,
        # and every check that reads it would pass.
        if not channel.permissions_for(me).read_message_history:
            raise Refused(403, "The bot cannot read that channel's history.")

        async for message in channel.history(limit=DUPLICATE_LOOKBACK):
            if message.author.id != self.bot.user.id or message.content != content:
                continue
            # The same answer to a different question is fine.
            answered = message.reference.message_id if message.reference else None
            if message_id is None or answered == message_id:
                raise Refused(409, f"Already posted: {message.jump_url}")

    async def _send(
        self, channel, content: str, dry_run: bool, label: str, target: discord.Message | None = None
    ) -> dict:
        if dry_run:
            return {"posted": False, "dry_run": True, "channel": channel.name, "content": content}

        try:
            sent = await channel.send(
                content,
                reference=target,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except DISCORD_ERRORS as exc:
            # The connection can drop after Discord took the message.
            await log_to_discord(
                f"⚠️ **{label}** may not have posted in {channel.mention}: "
                f"`{describe_exception(exc)}`"
            )
            raise
        log.info("%s: %s", label, sent.jump_url)
        await log_to_discord(f"💬 **{label}** posted in {channel.mention}: {sent.jump_url}")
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
