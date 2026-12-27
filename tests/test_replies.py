"""Approved replies and posts: who may post, where, what is refused, and the reminder clock.

No Discord and no DB. The endpoint is exercised over real HTTP on localhost
against fake channels, so the auth and body handling under test are the ones that
run in production.

    .venv/bin/python tests/test_replies.py

`config` is stubbed before the import because it fail-fasts on missing env vars
by design.
"""

import asyncio
import logging
import sys
import types
from datetime import timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


class _Config(types.ModuleType):
    """Any TAG_/CHANNEL_ id nudge.py reads at import, distinct per name."""

    def __getattr__(self, name: str) -> int:
        if name.startswith(("TAG_", "CHANNEL_")):
            return hash(name)
        raise AttributeError(name)


KEY = "k" * 40
FORUM, OTHER_FORUM, API, GENERAL, CHAT = (10**17 + n for n in range(1, 6))
THREAD, STRAY_THREAD, QUESTION, QUESTION_2, ME = (10**17 + n for n in range(11, 16))
POSTER, MICHAEL = (10**17 + n for n in range(21, 23))
NEW, FIXED, WONT_FIX = 1, 2, 3

config = _Config("config")
sys.modules["config"] = config
config.GUILD_ID = 1
config.FORUM_CHANNELS = {
    FORUM: {"resolve_tag": FIXED, "reject_tag": WONT_FIX, "initial_tags": [NEW], "label": "Fixed"}
}
config.REPLY_TEXT_CHANNELS = frozenset({API})
config.POST_CHANNELS = frozenset({CHAT})
config.REPLY_API_KEY = KEY
config.REPLY_PORT = 0

import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import cogs.nudge as nudge  # noqa: E402
import cogs.reactions as reactions  # noqa: E402
import cogs.replies as replies  # noqa: E402
import db  # noqa: E402
import resolve  # noqa: E402
from messages import TEAM_REPLY_FOOTER, is_team_reply, team_reply  # noqa: E402

logging.disable(logging.CRITICAL)

LOGGED: list[str] = []


async def _capture(message: str) -> None:
    LOGGED.append(message)


replies.log_to_discord = resolve.log_to_discord = _capture


class _Resp:
    status, reason = 404, "Not Found"


class _Message:
    def __init__(self, author_id, content, age=timedelta(), answers=None) -> None:
        self.id = QUESTION
        self.reference = types.SimpleNamespace(message_id=answers) if answers else None
        self.author = types.SimpleNamespace(id=author_id, bot=False)
        self.webhook_id = None
        self.is_system = lambda: False
        self.content = content
        self.created_at = discord.utils.utcnow() - age
        self.jump_url = "https://discord.test/jump"


class _Channel:
    """Shared by the two fakes below, which exist to satisfy the isinstance checks."""

    def setup(self, channel_id: int, history=()) -> "_Channel":
        self.id, self.name = channel_id, "somewhere"
        self.messages = list(history)  # newest first, as Discord returns them
        self.sent: list[tuple[str, dict]] = []
        self.send_error: Exception | None = None
        self.guild = types.SimpleNamespace(me=object())
        self.can_read = True
        self.starter = _Message(POSTER, "it broke")
        self.starter.id = channel_id
        self.reactions: list[tuple[int, str]] = []
        return self

    def get_partial_message(self, message_id: int):
        async def add_reaction(emoji: str) -> None:
            if not self.starter:
                raise discord.NotFound(_Resp(), "gone")
            self.reactions.append((message_id, emoji))
        return types.SimpleNamespace(add_reaction=add_reaction)

    mention = "<#1>"

    def permissions_for(self, member) -> discord.Permissions:
        assert member is self.guild.me
        return discord.Permissions(read_message_history=self.can_read)

    async def history(self, limit: int | None, after=None):
        for message in self.messages[:limit]:
            if after is None or message.created_at > after:
                yield message

    async def fetch_message(self, message_id: int):
        if self.starter and message_id == self.starter.id:
            return self.starter
        if message_id not in (QUESTION, QUESTION_2):
            raise discord.NotFound(_Resp(), "gone")
        message = _Message(99, "how do I get access?")
        message.id = message_id
        return message

    async def send(self, content: str, **options):
        await asyncio.sleep(0.01)  # a real send suspends, which is when a race happens
        if self.send_error:
            raise self.send_error
        self.sent.append((content, options))
        target = options.get("reference")
        message = _Message(ME, content, answers=target.id if target else None)
        self.messages.insert(0, message)
        return message


class _Forum(discord.ForumChannel):
    id = FORUM
    available_tags = [types.SimpleNamespace(id=t) for t in (NEW, FIXED, WONT_FIX)]

    def __init__(self) -> None:
        pass


class _Thread(_Channel, discord.Thread):
    applied_tags = ()  # a property on the real one

    def __init__(self, channel_id=THREAD, parent=FORUM, locked=False, history=(), tags=(NEW,)) -> None:
        self.setup(channel_id, history)
        self.parent_id, self.locked, self.archived = parent, locked, False
        self.applied_tags = [t for t in _Forum.available_tags if t.id in tags]
        self.saved_tags = self.applied_tags
        self.guild.get_channel = lambda _: _Forum()
        self.people = {POSTER: types.SimpleNamespace(
            id=POSTER, name="poster", display_name="The Poster", mention=f"<@{POSTER}>")}
        self.guild.get_member = self.people.get

        async def fetch_member(_):
            raise discord.NotFound(_Resp(), "gone")
        self.guild.fetch_member = fetch_member

    async def edit(self, applied_tags=None, archived=None):
        if applied_tags is not None:
            # Like the real one: this object keeps its old tags until the gateway updates it.
            self.saved_tags = applied_tags
        if archived is not None:
            self.archived = archived


class _Text(_Channel, discord.TextChannel):
    def __init__(self, channel_id=API) -> None:
        self.setup(channel_id)


class _Bot:
    user = types.SimpleNamespace(id=ME)
    pool = None
    games = types.SimpleNamespace(label=lambda game_id, default=None: "A Game")

    def __init__(self, *channels, ready=True, uncached=()) -> None:
        self.channels = {c.id: c for c in channels}
        self.uncached = {c.id: c for c in uncached}
        self.ready = ready

    def is_ready(self) -> bool:
        return self.ready

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        if channel_id in self.uncached:
            return self.uncached[channel_id]
        raise discord.NotFound(_Resp(), "gone")


def _post(bot, *bodies, key=KEY, raw=None, together=False, before_each=None, content_type=None,
          route="/replies"):
    """POST each body to one server; returns [(status, json)]."""
    async def go():
        LOGGED.clear()
        out = []
        cog = replies.Replies(bot)
        async with TestClient(TestServer(cog.build_app())) as client:
            headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
            if content_type:
                headers["Content-Type"] = content_type

            async def one(body):
                if before_each:
                    before_each(cog)
                kwargs = {"data": raw} if raw is not None else {"json": body}
                resp = await client.post(route, headers=headers, **kwargs)
                return resp.status, await resp.json()

            if together:
                return await asyncio.gather(*map(one, bodies))
            for body in bodies or (None,):
                out.append(await one(body))
        return out
    return asyncio.run(go())


def _body(channel_id=THREAD, text="We fixed this.", **extra) -> dict:
    return {"channel_id": str(channel_id), "text": text, **extra}


# -- posting ---------------------------------------------------------------

def test_posts_in_a_forum_thread_with_footer_and_no_pings() -> None:
    thread = _Thread()
    [(status, data)] = _post(_Bot(thread), _body(text="Hi @everyone, fixed."))
    assert (status, data["posted"]) == (200, True), data
    [(content, options)] = thread.sent
    assert content == f"Hi @everyone, fixed.\n\n{TEAM_REPLY_FOOTER}"
    assert options["allowed_mentions"].to_dict() == {"parse": []}
    assert len(LOGGED) == 1 and "https://discord.test/jump" in LOGGED[0]
    assert "Approved reply" in LOGGED[0]


def test_text_channel_reply_answers_a_message_without_pinging() -> None:
    api = _Text()
    [(status, _)] = _post(_Bot(api), _body(API, message_id=str(QUESTION)))
    assert status == 200
    [(_, options)] = api.sent
    assert options["reference"].id == QUESTION and options["mention_author"] is False


def test_text_channel_needs_a_real_message() -> None:
    api = _Text()
    results = _post(_Bot(api), _body(API), _body(API, message_id=str(10**17)))
    assert [s for s, _ in results] == [400, 404] and not api.sent


def test_dry_run_checks_and_posts_nothing() -> None:
    thread = _Thread()
    [(status, data)] = _post(_Bot(thread), _body(dry_run=True))
    assert status == 200 and data["posted"] is False and not thread.sent and not LOGGED


# -- notifying and closing --------------------------------------------------

def _database(request=None, resolves=True) -> list[tuple]:
    """Point the DB helpers at one request row; returns the writes they are asked for."""
    writes: list[tuple] = []

    async def approvers(pool):
        return [str(MICHAEL)]

    async def by_thread(pool, thread_id):
        return request

    async def resolve_request(pool, thread_id, resolved_by):
        writes.append((thread_id, resolved_by))
        return resolves

    db.get_super_admin_discord_ids = approvers
    db.get_request_by_thread = by_thread
    db.resolve_request = resolve_request
    return writes


def _request(status="pending") -> dict:
    return {"id": 77, "status": status, "scene_id": None, "game_id": "a"}


def _closing(**extra) -> dict:
    return _body(close=True, approved_by=str(MICHAEL), **extra)


def _tags(thread) -> list[int]:
    return [t.id for t in thread.saved_tags]


def _filer(discord_id, error=None) -> None:
    async def lookup(pool, thread_id):
        assert thread_id == str(THREAD)
        if error:
            raise error
        return discord_id
    db.get_filer_discord_id = lookup


def _form_thread() -> _Thread:
    thread = _Thread()
    thread.starter.webhook_id = 5
    return thread


def test_a_form_post_mentions_the_person_who_filed_it() -> None:
    _filer(POSTER)
    thread = _form_thread()
    [(_, dry)] = _post(_Bot(thread), _body(notify=True, dry_run=True))
    results = _post(_Bot(thread), _body(notify=True), _body(notify=True), _body())
    assert [s for s, _ in results] == [200, 409, 409]  # the mention does not hide a repeat
    [(content, options)] = thread.sent
    assert content == dry["content"] == f"<@{POSTER}> {team_reply('We fixed this.')}"
    assert options["allowed_mentions"].to_dict() == {"parse": [], "users": [POSTER]}
    assert "The Poster" in dry["would_notify"]


def test_a_form_post_without_notify_mentions_nobody() -> None:
    thread = _form_thread()
    assert _post(_Bot(thread), _body())[0][0] == 200
    assert thread.sent[0][0] == team_reply("We fixed this.")
    assert thread.sent[0][1]["allowed_mentions"].to_dict() == {"parse": []}


def test_a_form_mention_that_cannot_work_posts_nothing() -> None:
    thread = _form_thread()
    _filer(POSTER)
    fits_alone = "x" * (2000 - len(TEAM_REPLY_FOOTER) - 2)
    assert _post(_Bot(thread), _body(text=fits_alone, notify=True))[0][0] == 400
    _filer(None, error=replies.asyncpg.InsufficientPrivilegeError("no"))
    assert _post(_Bot(thread), _body(notify=True))[0][0] == 503
    _filer(MICHAEL)  # linked, but not in the server
    assert _post(_Bot(thread), _body(notify=True))[0][0] == 409
    assert not thread.sent


def test_a_thread_reply_answers_the_first_post_and_pings_only_when_asked() -> None:
    quiet, loud = _Thread(), _Thread()
    assert _post(_Bot(quiet), _body())[0][0] == 200
    assert _post(_Bot(loud), _body(text="Hi @everyone <@1>", notify=True))[0][0] == 200
    assert "notifying" in LOGGED[0] and f"<@{POSTER}>" in LOGGED[0]
    for thread, pings in ((quiet, False), (loud, True)):
        [(_, options)] = thread.sent
        assert options["reference"].id == THREAD and options["mention_author"] is pings
        assert options["allowed_mentions"].to_dict() == (
            {"parse": [], "users": [POSTER]} if pings else {"parse": []}
        )


def test_a_deleted_first_post_still_takes_a_quiet_reply() -> None:
    thread = _Thread()
    thread.starter = None
    results = _post(_Bot(thread), _body(notify=True), _body())
    assert [s for s, _ in results] == [409, 200]
    assert thread.sent[0][1]["reference"] is None


def test_nobody_reachable_means_no_post() -> None:
    _filer(None)
    form, bot_post, gone = _form_thread(), _Thread(), _Thread()
    bot_post.starter.author.bot = True
    gone.people.clear()
    for thread in (form, bot_post, gone):
        assert _post(_Bot(thread), _body(notify=True))[0][0] == 409 and not thread.sent


def test_a_dry_run_names_who_and_what_and_changes_nothing() -> None:
    writes, thread = _database(_request()), _Thread()
    [(status, data)] = _post(_Bot(thread), _closing(notify=True, dry_run=True))
    assert status == 200 and data["would_notify"] == f"The Poster (@poster, {POSTER})", data
    assert data["would_close"]["request"] == 77 and data["would_close"]["tag"] == "Fixed"
    assert not (thread.sent or writes or thread.reactions or LOGGED) and _tags(thread) == [NEW]

    _database(None)
    [(_, data)] = _post(_Bot(thread), _closing(dry_run=True))
    assert data["would_close"]["request"] is None and "stays open" in data["would_close"]["note"]
    [(_, data)] = _post(_Bot(thread), _body(dry_run=True))
    assert data["would_notify"] is None and data["would_close"] is None


def test_close_replies_then_resolves_tags_and_reacts() -> None:
    writes, thread = _database(_request()), _Thread()
    [(status, data)] = _post(_Bot(thread), _closing())
    assert status == 200 and data["posted"] and data["closed"] and data["close_problem"] is None, data
    assert writes == [(str(THREAD), str(MICHAEL))]
    assert _tags(thread) == [FIXED] and thread.reactions == [(THREAD, "\u2705")]
    assert [c for c, _ in thread.sent][1] == "\u2705 **Fixed** \u2014 A Game by the DigiLab team"
    assert "Request #77" in LOGGED[1] and f"approved by <@{MICHAEL}>" in LOGGED[1]


def test_close_without_a_linked_request_only_touches_the_thread() -> None:
    writes, thread = _database(None), _Thread()
    assert _post(_Bot(thread), _closing())[0][1]["closed"] is True
    assert not writes and _tags(thread) == [FIXED]


def test_a_finished_request_or_thread_is_never_closed_again() -> None:
    for status in db.TERMINAL_STATUSES:
        writes, thread = _database(_request(status)), _Thread()
        assert _post(_Bot(thread), _closing())[0][0] == 409 and not (writes or thread.sent)
    _database(None)
    for tag in (FIXED, WONT_FIX):
        thread = _Thread(tags=(tag,))
        assert _post(_Bot(thread), _closing())[0][0] == 409 and not thread.sent
    _database(_request())  # the site never heard about the Won't Fix
    thread = _Thread(tags=(WONT_FIX,))
    assert _post(_Bot(thread), _closing())[0][0] == 409 and not thread.sent
    assert _post(_Bot(_Thread(tags=(FIXED,))), _closing())[0][1]["closed"] is True


def test_a_missing_check_mark_does_not_fail_the_close() -> None:
    _database(_request())
    thread = _Thread()
    thread.starter = None
    [(_, data)] = _post(_Bot(thread), _closing())
    assert data["closed"] is True and data["close_problem"] is None and _tags(thread) == [FIXED]


def test_the_same_words_to_another_message_are_not_a_repeat() -> None:
    words = team_reply("We fixed this.")
    assert _post(_Bot(_Thread(history=[_Message(ME, words, answers=QUESTION)])), _body())[0][0] == 200
    assert _post(_Bot(_Thread(history=[_Message(ME, words, answers=THREAD)])), _body())[0][0] == 409


def test_a_system_message_is_refused_before_posting() -> None:
    thread = _Thread()
    thread.starter.is_system = lambda: True
    assert _post(_Bot(thread), _body())[0][0] == 409 and not thread.sent


def test_close_needs_a_super_admin_and_a_forum_thread() -> None:
    _database(_request())
    thread, api = _Thread(), _Text()
    results = _post(
        _Bot(thread, api),
        _body(close=True), _body(approved_by=str(MICHAEL)), _body(close="yes", approved_by=str(MICHAEL)),
        _body(close=True, approved_by="0" * 17),
        _body(close=True, approved_by=str(POSTER)),
        _closing(channel_id=API, message_id=str(QUESTION)),
    )
    assert [s for s, _ in results] == [400, 400, 400, 400, 403, 400]
    assert not (thread.sent or api.sent)


def test_an_answer_already_posted_can_still_be_closed() -> None:
    writes = _database(_request())
    thread = _Thread(history=[_Message(ME, team_reply("We fixed this."))])
    thread.archived = True
    thread.people.clear()  # nobody is notified again, so it does not matter who is left
    [(status, data)] = _post(_Bot(thread), _closing(notify=True))
    assert status == 200 and data["posted"] is False and data["closed"] is True, data
    assert len(thread.sent) == 1 and "by the DigiLab team" in thread.sent[0][0]
    assert writes and not thread.archived


def test_a_failed_close_is_reported_with_the_reply_still_posted() -> None:
    _database(_request(), resolves=False)  # finished by someone else in between
    thread = _Thread()
    [(status, data)] = _post(_Bot(thread), _closing())
    assert status == 200 and data["posted"] and data["closed"] is False
    assert _tags(thread) == [NEW] and not thread.reactions and "Approved close" in LOGGED[-1]

    async def broken(*_):
        raise RuntimeError("boom")

    db.resolve_request = broken
    [(status, data)] = _post(_Bot(_Thread()), _closing())
    assert status == 200 and data["posted"] and "boom" in data["close_problem"]

    _database(_request())
    thread = _Thread()
    thread.guild.get_channel = lambda _: None  # the forum is not cached, so no tags
    assert "tag" in _post(_Bot(thread), _closing())[0][1]["close_problem"]


def test_a_persons_check_mark_still_closes_and_names_them() -> None:
    async def react(request, tags=(NEW,)):
        LOGGED.clear()
        thread = _Thread(tags=tags)
        member = types.SimpleNamespace(id=POSTER, mention=f"<@{POSTER}>", roles=[types.SimpleNamespace(id=9)])
        thread.guild.get_member = lambda _: member
        cog = reactions.Reactions(_Bot())
        handler = cog._resolve_app_thread if request else cog._resolve_manual_thread
        args = [request] if request else []
        payload = types.SimpleNamespace(user_id=POSTER)
        await handler(thread, config.FORUM_CHANNELS[FORUM], *args, thread.guild, payload)
        return thread

    async def access(pool, user_id, game_id):
        return types.SimpleNamespace(covers=lambda scene_id: True)

    db.get_admin_access_for_user = access
    config.DIGILAB_ROLE_IDS = {9}
    for request in (_request(), None):
        writes = _database(request)
        thread = asyncio.run(react(request))
        assert writes == ([(str(THREAD), str(POSTER))] if request else [])
        assert _tags(thread) == [FIXED] and len(LOGGED) == 1
        assert thread.sent[0][0].endswith(f"by <@{POSTER}>")

    writes = _database(_request("rejected"))
    assert not asyncio.run(react(_request("rejected"))).sent and not writes
    assert not asyncio.run(react(None, tags=(FIXED,))).sent


def test_a_database_failure_posts_nothing() -> None:
    _database(_request())

    async def down(*_):
        raise TimeoutError()

    db.get_request_by_thread = down
    thread = _Thread()
    assert _post(_Bot(thread), _closing())[0][0] == 503 and not thread.sent


# -- new posts -------------------------------------------------------------

def test_a_new_post_goes_out_with_footer_and_no_pings() -> None:
    chat = _Text(CHAT)
    [(status, data)] = _post(_Bot(chat), _body(CHAT, "New set @everyone"), route="/posts")
    assert (status, data["posted"]) == (200, True), data
    [(content, options)] = chat.sent
    assert content == f"New set @everyone\n\n{TEAM_REPLY_FOOTER}"
    assert options["allowed_mentions"].to_dict() == {"parse": []} and options["reference"] is None
    assert len(LOGGED) == 1 and "Approved post" in LOGGED[0]


def test_replies_and_posts_have_separate_channel_lists() -> None:
    chat, api, thread, general = _Text(CHAT), _Text(API), _Thread(), _Text(GENERAL)
    bot = _Bot(chat, api, thread, general)
    posts = _post(bot, _body(API), _body(THREAD), _body(GENERAL), route="/posts")
    assert [s for s, _ in posts] == [403, 403, 403]
    [(status, _)] = _post(bot, _body(CHAT, message_id=str(QUESTION)))
    assert status == 403
    assert not (chat.sent or api.sent or thread.sent or general.sent)


def test_a_new_post_cannot_name_a_message() -> None:
    chat = _Text(CHAT)
    for extra in ({"notify": True}, {"close": True, "approved_by": str(MICHAEL)}):
        assert _post(_Bot(chat), _body(CHAT, **extra), route="/posts")[0][0] == 400
    [(status, _)] = _post(_Bot(chat), _body(CHAT, message_id=str(QUESTION)), route="/posts")
    assert status == 400 and not chat.sent


def _post_after(*history) -> int:
    chat = _Text(CHAT)
    chat.messages = list(history)
    return _post(_Bot(chat), _body(CHAT, "Fresh news"), route="/posts")[0][0]


def test_one_new_post_per_channel_per_day() -> None:
    chatter = [_Message(99, "hello")] * 150
    hour = timedelta(hours=1)
    assert _post_after(*chatter, _Message(ME, team_reply("Earlier news"), 23 * hour)) == 409
    assert _post_after(_Message(ME, team_reply("Earlier news"), 25 * hour)) == 200
    # None of these is a new post of ours.
    assert _post_after(_Message(ME, team_reply("An answer"), hour, answers=QUESTION)) == 200
    assert _post_after(_Message(ME, "automatic", hour)) == 200
    assert _post_after(_Message(99, team_reply("Imitation"), hour)) == 200


def test_an_old_post_is_not_repeated() -> None:
    assert _post_after(_Message(ME, team_reply("Fresh news"), timedelta(days=2))) == 409


def test_unreadable_history_is_refused_not_read_as_empty() -> None:
    chat, thread = _Text(CHAT), _Thread()
    chat.can_read = thread.can_read = False
    assert _post(_Bot(chat), _body(CHAT), route="/posts")[0][0] == 403
    assert _post(_Bot(thread), _body())[0][0] == 403
    assert not chat.sent and not thread.sent


def test_an_uncached_server_is_refused_until_the_bot_is_back() -> None:
    chat, thread = _Text(CHAT), _Thread()
    chat.guild.me = thread.guild.me = None
    assert _post(_Bot(chat), _body(CHAT), route="/posts")[0][0] == 503
    assert _post(_Bot(thread), _body())[0][0] == 503
    assert not chat.sent and not thread.sent


def test_a_listed_id_that_is_not_a_text_channel_is_refused() -> None:
    assert _post(_Bot(_Thread(CHAT)), _body(CHAT), route="/posts")[0][0] == 403


def test_posts_share_the_readiness_rate_and_failure_handling() -> None:
    assert _post(_Bot(_Text(CHAT), ready=False), _body(CHAT), route="/posts")[0][0] == 503

    bodies = [_body(CHAT, dry_run=True)] * (replies.RATE_LIMIT_REQUESTS + 1)
    assert _post(_Bot(_Text(CHAT)), *bodies, route="/posts")[-1][0] == 429

    chat = _Text(CHAT)
    chat.send_error = TimeoutError()
    assert _post(_Bot(chat), _body(CHAT), route="/posts")[0][0] == 502
    assert len(LOGGED) == 1 and "Approved post** may not have posted" in LOGGED[0]


def test_a_dry_run_post_and_a_bad_key_post_nothing() -> None:
    chat = _Text(CHAT)
    [(status, data)] = _post(_Bot(chat), _body(CHAT, dry_run=True), route="/posts")
    assert status == 200 and data["posted"] is False
    assert _post(_Bot(chat), _body(CHAT), key="wrong", route="/posts")[0][0] == 401
    assert not chat.sent and not LOGGED


# -- refusals --------------------------------------------------------------

def test_wrong_or_missing_key_is_refused() -> None:
    thread = _Thread()
    for key in ("wrong", "", None, KEY + "x", KEY[:-1]):
        [(status, _)] = _post(_Bot(thread), _body(), key=key)
        assert status == 401, key
    assert not thread.sent
    assert not replies.key_matches("Bearer ", "")  # an unset key matches nothing


def test_only_listed_places_accept_replies() -> None:
    stray, general = _Thread(STRAY_THREAD, OTHER_FORUM), _Text(GENERAL)
    results = _post(
        _Bot(stray, general),
        _body(STRAY_THREAD), _body(GENERAL, message_id=str(QUESTION)), _body(10**17),
    )
    assert [s for s, _ in results] == [403, 403, 404]
    assert not (stray.sent or general.sent)


def test_an_archived_thread_is_fetched_and_still_checked() -> None:
    archived, stray = _Thread(), _Thread(STRAY_THREAD, OTHER_FORUM)
    results = _post(_Bot(uncached=(archived, stray)), _body(), _body(STRAY_THREAD))
    assert [s for s, _ in results] == [200, 403] and len(archived.sent) == 1


def test_locked_thread_is_refused() -> None:
    thread = _Thread(locked=True)
    assert _post(_Bot(thread), _body())[0][0] == 409 and not thread.sent


def test_same_text_is_not_posted_twice() -> None:
    thread = _Thread()
    results = _post(_Bot(thread), _body(), _body())
    assert [s for s, _ in results] == [200, 409] and len(thread.sent) == 1


def test_two_copies_at_once_post_once() -> None:
    thread = _Thread()
    results = _post(_Bot(thread), _body(), _body(), together=True)
    assert sorted(s for s, _ in results) == [200, 409] and len(thread.sent) == 1


def test_the_same_answer_can_go_to_two_questions() -> None:
    api = _Text()
    first, second = (_body(API, message_id=str(q)) for q in (QUESTION, QUESTION_2))
    results = _post(_Bot(api), first, second, first)
    assert [s for s, _ in results] == [200, 200, 409] and len(api.sent) == 2


def test_text_that_opens_with_a_mention_is_not_posted_twice() -> None:
    thread = _Thread()
    results = _post(_Bot(thread), *[_body(text="<@123> we fixed this")] * 2)
    assert [s for s, _ in results] == [200, 409]


def test_someone_else_posting_the_text_is_not_a_duplicate() -> None:
    thread = _Thread(history=[_Message(99, team_reply("We fixed this."))])
    assert _post(_Bot(thread), _body())[0][0] == 200


def test_a_failed_send_is_reported_and_logged() -> None:
    for error in (discord.HTTPException(_Resp(), "no"), aiohttp.ClientOSError(104, "reset"), TimeoutError()):
        thread = _Thread()
        thread.send_error = error
        [(status, data)] = _post(_Bot(thread), _body())
        assert status == 502 and "before retrying" in data["error"], error
        assert len(LOGGED) == 1 and "may not have posted" in LOGGED[0]


def test_bad_bodies_are_refused() -> None:
    thread = _Thread()
    fits = "x" * (2000 - len(TEAM_REPLY_FOOTER) - 2)
    bad = [
        [], _body(text="  "), _body(text=None), _body(text=TEAM_REPLY_FOOTER), _body(text=fits + "x"),
        _body(text="your key is dl_k_abc123"), _body(text="dl_k_-bc123"),
        _body(text=r"dl\_k\_abc123"), {"channel_id": THREAD, "text": "hi"},
        _body(message_id="abc"), _body(dry_run="yes"), _body(dryrun=True),
    ]
    assert [s for s, _ in _post(_Bot(thread), *bad)] == [400] * len(bad)
    for raw, content_type in (
        (b"{nope", None), (b"[" * 15000, None), (b"{}", "application/json; charset=nope"),
    ):
        assert _post(_Bot(thread), raw=raw, content_type=content_type)[0][0] == 400
    assert not thread.sent
    assert _post(_Bot(thread), _body(text=fits))[0][0] == 200


def test_rate_limit_counts_every_request_and_expires() -> None:
    limit = replies.RATE_LIMIT_REQUESTS
    bodies = [_body(dry_run=True)] * (limit + 1)
    assert [s for s, _ in _post(_Bot(_Thread()), *bodies)] == [200] * limit + [429]

    def age(cog) -> None:
        cog._requests = replies.deque(t - replies.RATE_LIMIT_SECONDS for t in cog._requests)

    assert {s for s, _ in _post(_Bot(_Thread()), *bodies, before_each=age)} == {200}


def test_not_ready_is_refused() -> None:
    assert _post(_Bot(_Thread(), ready=False), _body())[0][0] == 503


# -- startup ---------------------------------------------------------------

def test_startup_never_raises_and_stays_off_without_a_good_key() -> None:
    async def load(key, start=None):
        LOGGED.clear()
        cog = replies.Replies(_Bot())
        if start:
            cog._start_server = start
        config.REPLY_API_KEY = key
        try:
            await cog.cog_load()
            return cog._runner is not None, len(LOGGED)
        finally:
            config.REPLY_API_KEY = KEY
            await cog.cog_unload()

    async def broken():
        raise OSError("port in use")

    assert asyncio.run(load("")) == (False, 0)
    assert asyncio.run(load("short")) == (False, 1)
    assert asyncio.run(load(KEY, broken)) == (False, 1)
    assert asyncio.run(load(KEY)) == (True, 0)


# -- the reminder clock ----------------------------------------------------

def _evaluate(*history):
    thread = _Thread(history=history)
    return asyncio.run(nudge.Nudge(_Bot())._evaluate(thread, discord.utils.utcnow()))


def test_an_approved_reply_restarts_the_reminder_clock() -> None:
    report = _Message(99, "it broke", timedelta(days=31))
    bell = _Message(ME, "\U0001f514 **Reminder**", timedelta(days=28))
    auto = _Message(ME, "\U0001f41b **Bug Report**", timedelta(days=4))
    answer = _Message(ME, team_reply("We fixed this."), timedelta(days=4))

    assert _evaluate(auto, bell, report) == ("archive", 31)  # automatic posts still don't count
    assert _evaluate(answer, bell, report) == ("nudge", 4)


def test_footer_is_added_once() -> None:
    once = team_reply("Fixed.")
    assert team_reply(once) == once and is_team_reply(once)


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
        else:
            print(f"ok   {name}")
    sys.exit(1 if failures else 0)
