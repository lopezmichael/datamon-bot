"""Approved replies: a small HTTP endpoint that posts text a person signed off on.

The bot cannot check that approval. Whoever holds REPLY_API_KEY is trusted to
have it, so everything here limits what the key can do: one action, a short list
of places, no pings, a rate limit, and a line in #bot-log for every post.

    POST /replies
    Authorization: Bearer <REPLY_API_KEY>
    {"channel_id": "<forum thread or text channel>",
     "message_id": "<message to answer>",
     "text": "...",
     "dry_run": false}

`message_id` is optional in a forum thread and required in a text channel, where
a reply that answers nobody would be an announcement. IDs are strings, because a
snowflake does not survive a JSON number in every client. `dry_run` runs every
check and posts nothing.
"""

import asyncio
import hmac
import logging
import re
import time
from collections import deque

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

import config
from messages import team_reply
from utils import describe_exception, log_to_discord

log = logging.getLogger(__name__)

MIN_KEY_CHARS = 32
MAX_MESSAGE_CHARS = 2000
MAX_BODY_BYTES = 16 * 1024
# How far back to look for the same text before posting it again.
DUPLICATE_LOOKBACK = 50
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


def parse_request(body: object) -> tuple[int, int | None, str, bool]:
    """(channel_id, message_id, finished text, dry_run), or Refused."""
    if not isinstance(body, dict):
        raise Refused(400, "Body must be a JSON object.")

    unknown = body.keys() - {"channel_id", "message_id", "text", "dry_run"}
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
            400, f"Reply is {len(content)} characters with its footer; the limit is {MAX_MESSAGE_CHARS}."
        )
    if _API_KEY.search(content.replace("\\", "")):
        raise Refused(400, "Reply looks like it contains a DigiLab API key.")

    return int(channel_id), int(message_id) if message_id else None, content, dry_run


class Replies(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._runner: web.AppRunner | None = None
        # One request at a time, so two copies of the same reply cannot both pass
        # the duplicate check before either is posted.
        self._lock = asyncio.Lock()
        self._requests: deque[float] = deque()

    # -- lifecycle -----------------------------------------------------------

    async def cog_load(self) -> None:
        if not config.REPLY_API_KEY:
            log.info("Approved replies are off (no REPLY_API_KEY)")
            return
        if len(config.REPLY_API_KEY) < MIN_KEY_CHARS:
            log.error("Approved replies are off: REPLY_API_KEY is under %d characters", MIN_KEY_CHARS)
            await log_to_discord(
                f"⚠️ **Approved replies** are off: the key is shorter than {MIN_KEY_CHARS} characters."
            )
            return

        # An exception escaping cog_load stops the whole bot from booting, and
        # nothing here is worth that.
        try:
            await self._start_server()
        except Exception as exc:
            log.exception("Approved replies failed to start")
            await self._stop_server()
            await log_to_discord(
                f"⚠️ **Approved replies** failed to start: `{describe_exception(exc)}`"
            )

    async def cog_unload(self) -> None:
        await self._stop_server()

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY_BYTES)
        app.router.add_post("/replies", self.handle)
        return app

    async def _start_server(self) -> None:
        self._runner = web.AppRunner(self.build_app(), access_log=None, shutdown_timeout=5)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", config.REPLY_PORT).start()
        log.info(
            "Approved replies listening on port %d (%d forums, %d text channels)",
            config.REPLY_PORT, len(config.FORUM_CHANNELS), len(config.REPLY_TEXT_CHANNELS),
        )

    async def _stop_server(self) -> None:
        runner, self._runner = self._runner, None
        if runner:
            await runner.cleanup()

    # -- the endpoint --------------------------------------------------------

    async def handle(self, request: web.Request) -> web.Response:
        # Before anything else, so a stranger learns nothing from the answer.
        if not key_matches(request.headers.get("Authorization"), config.REPLY_API_KEY):
            return web.json_response({"error": "Unauthorized."}, status=401)

        try:
            try:
                body = await request.json()
            except (ValueError, LookupError, RecursionError):  # bad JSON, charset or nesting
                raise Refused(400, "Body must be valid JSON.") from None
            channel_id, message_id, content, dry_run = parse_request(body)
            async with self._lock:
                result = await self._reply(channel_id, message_id, content, dry_run)
        except Refused as refusal:
            log.warning("Reply request refused: %s", refusal.reason)
            return web.json_response({"error": refusal.reason}, status=refusal.status)
        except DISCORD_ERRORS as exc:
            log.exception("Discord call failed for a reply request")
            return web.json_response(
                {"error": f"Discord error, check the channel before retrying: {describe_exception(exc)}"},
                status=502,
            )
        return web.json_response(result)

    async def _reply(
        self, channel_id: int, message_id: int | None, content: str, dry_run: bool
    ) -> dict:
        if not self.bot.is_ready():
            raise Refused(503, "The bot is still connecting to Discord.")
        self._check_rate()

        channel = await self._get_target(channel_id)
        is_thread = isinstance(channel, discord.Thread)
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

        async for message in channel.history(limit=DUPLICATE_LOOKBACK):
            if message.author.id != self.bot.user.id or message.content != content:
                continue
            # The same answer to a different question is fine.
            answered = message.reference.message_id if message.reference else None
            if message_id is None or answered == message_id:
                raise Refused(409, f"Already posted: {message.jump_url}")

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
                f"⚠️ **Approved reply** may not have posted in {channel.mention}: "
                f"`{describe_exception(exc)}`"
            )
            raise
        log.info("Posted an approved reply: %s", sent.jump_url)
        await log_to_discord(f"💬 **Approved reply** posted in {channel.mention}: {sent.jump_url}")
        return {"posted": True, "message_id": str(sent.id), "url": sent.jump_url}

    def _check_rate(self) -> None:
        now = time.monotonic()
        while self._requests and now - self._requests[0] >= RATE_LIMIT_SECONDS:
            self._requests.popleft()
        if len(self._requests) >= RATE_LIMIT_REQUESTS:
            raise Refused(429, "Too many requests in the last few minutes.")
        self._requests.append(now)

    async def _get_target(self, channel_id: int) -> discord.Thread | discord.TextChannel:
        """The thread or channel to post in, if it is one we may post in."""
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            # Archived threads are never in the cache.
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.InvalidData):
                raise Refused(404, "No such channel or thread.") from None

        if isinstance(channel, discord.Thread) and channel.parent_id in config.FORUM_CHANNELS:
            return channel
        if isinstance(channel, discord.TextChannel) and channel.id in config.REPLY_TEXT_CHANNELS:
            return channel
        raise Refused(403, "Replies are not allowed there.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Replies(bot))
