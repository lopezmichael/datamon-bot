"""Closing a forum thread: the steps shared by a person's ✅ and an approved close.

Whoever calls this has already decided the thread may be closed. The two callers
check that differently (cogs/reactions.py by who reacted, cogs/replies.py by who
approved), so the check stays with them.
"""

import logging

import discord

import db
from utils import apply_resolve_tag, log_to_discord

log = logging.getLogger(__name__)


async def resolve_thread(
    bot,
    thread: discord.Thread,
    forum_config: dict,
    request,
    resolver_id: int,
    closed_by: str,
    logged_by: str | None = None,
) -> str | None:
    """Resolve the linked request, swap the tags, and say so in the thread and #bot-log.

    `request` is the thread's `admin_requests` row, or None for a thread that has
    none; then only the thread changes. `closed_by` is how the thread names who
    closed it, `logged_by` how #bot-log does when that should say more.

    Returns what went wrong, or None. A request that was finished meanwhile is
    left alone, and so is its thread.
    """
    if request and not await db.resolve_request(bot.pool, str(thread.id), str(resolver_id)):
        return "Someone else finished the request first."

    label = forum_config["label"]
    logged_by = logged_by or closed_by
    # False also means the tags were already right.
    tagged = await apply_resolve_tag(thread, thread.guild, forum_config)
    tagged = tagged or forum_config["resolve_tag"] in {t.id for t in thread.applied_tags}

    game_label = bot.games.label(request["game_id"], default="") if request else ""
    scope = f" \u2014 {game_label}" if game_label else ""
    try:
        await thread.send(f"\u2705 **{label}**{scope} by {closed_by}")
    except discord.Forbidden:
        pass

    if request:
        scene_info = f" in scene #{request['scene_id']}" if request["scene_id"] else ""
        await log_to_discord(
            f"Request #{request['id']} **{label.lower()}** by {logged_by}"
            f"{scene_info} ({bot.games.label(request['game_id'])})"
        )
        log.info("Request #%d resolved by %s", request["id"], resolver_id)
    else:
        await log_to_discord(f"Manual thread **{label.lower()}** by {logged_by} in {thread.mention}")
        log.info("Manual thread %s resolved by %s", thread.id, resolver_id)
    return None if tagged else "The thread's tag could not be changed."
