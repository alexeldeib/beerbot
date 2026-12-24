"""Beerius's tools for the explicit model tool loop (model_runtime.run_tools).

Each tool is an async closure that captures a ToolContext, binding group_id,
message_id, and sender info so the AI never sees security-sensitive identifiers.
"""

import logging
import inspect
from functools import wraps
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from .config import EASTERN
from .models import DrinkType
from .database import execution_scope
from .repositories import beer_repo, debt_repo, user_repo, zyn_repo

logger = logging.getLogger(__name__)


@dataclass
class ToolContext:
    """Context injected into tool closures via the factory."""

    group_id: str
    message_id: str
    sender_id: str
    sender_name: str
    sender_avatar_url: str | None
    mentioned_users: list[tuple[str, str]]  # (user_id, name)
    replied_to_user: tuple[str, str] | None = None  # (user_id, name) from reply context
    is_owner: bool = False  # From the sender's GroupMe id, never from the model.
    # When GroupMe received the message: a backlog still counts on the day it was sent.
    sent_at: datetime | None = None
    may_hand_off: bool = False  # Offer hand_to_beerdev: never on a message beerdev handed over.
    tools_called: bool = field(default=False, init=False)
    reply_text: str | None = field(default=None, init=False)
    handed_off: bool = field(default=False, init=False)  # hand_to_beerdev ran: beerdev answers.


def _validate_user_id(ctx: ToolContext, user_id: str | None) -> str:
    """Validate and resolve a user_id, defaulting to sender."""
    if user_id is None:
        return ctx.sender_id
    allowed = {ctx.sender_id} | {uid for uid, _ in ctx.mentioned_users}
    if ctx.replied_to_user:
        allowed.add(ctx.replied_to_user[0])
    if user_id not in allowed:
        raise ValueError(f"Cannot target user {user_id}: not sender or mentioned")
    return user_id


def _resolve_name(ctx: ToolContext, user_id: str) -> str:
    """Get display name for a user_id from context."""
    if user_id == ctx.sender_id:
        return ctx.sender_name
    for uid, name in ctx.mentioned_users:
        if uid == user_id:
            return name
    if ctx.replied_to_user and ctx.replied_to_user[0] == user_id:
        return ctx.replied_to_user[1]
    return f"User {user_id[-4:]}"


def _resolve_avatar(ctx: ToolContext, user_id: str) -> str | None:
    """Get avatar URL for a user_id from context."""
    if user_id == ctx.sender_id:
        return ctx.sender_avatar_url
    return None


async def _get_or_create_user(ctx: ToolContext, user_id: str):
    """Get or create a user from context info."""
    return await user_repo.get_or_create(
        groupme_user_id=user_id,
        name=_resolve_name(ctx, user_id),
        avatar_url=_resolve_avatar(ctx, user_id),
    )


def _summary(stats) -> dict:
    """A group's totals, as the stats tools report them."""
    return {
        "total": stats.total_beers,
        "drinkers": stats.unique_drinkers,
        "type_breakdown": stats.drink_type_counts,
        "top_users": [{"name": u.name, "count": u.total_beers} for u in stats.user_stats[:10]],
    }


def create_tools(ctx: ToolContext) -> list[Callable]:
    """Create tool closures bound to the given request context, audited (see `audit`)."""

    # === WRITE TOOLS ===

    async def log_drinks(
        count: int,
        drink_type: str,
        target_user_ids: list[str] | None = None,
        occurred_at: str | None = None,
    ) -> dict:
        """Log drinks for one or more users. Use when someone is drinking now, or reports
        their own drinks from the past (set occurred_at).

        Args:
            count: Number of drinks to log, between 1 and 20.
            drink_type: Type of drink: beer, wine, cocktail, or claw.
            target_user_ids: User IDs to log for. Defaults to the message sender.
                When specified, logs ONLY for those users (not the sender unless included).
            occurred_at: Optional ISO date or datetime when the drinks were had, for a
                retroactive entry ("had 2 beers last night"). Omit for drinks happening now.
                Never in the future; non-owners may go back up to 30 days.
        """
        count = max(1, min(100 if ctx.is_owner else 20, count))
        dt = DrinkType.from_string(drink_type)
        logged_at = ctx.sent_at
        if occurred_at:
            try:
                parsed = datetime.fromisoformat(occurred_at.strip().replace("Z", "+00:00"))
            except ValueError:
                return {"error": "occurred_at must be an ISO date or datetime", "results": []}
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=EASTERN)
            if parsed > ctx.sent_at:
                return {"error": "occurred_at cannot be in the future", "results": []}
            if not ctx.is_owner and parsed < ctx.sent_at - timedelta(days=30):
                return {"error": "occurred_at is more than 30 days back", "results": []}
            logged_at = parsed

        # Determine who to log for
        if target_user_ids:
            user_ids = [_validate_user_id(ctx, uid) for uid in target_user_ids]
        else:
            user_ids = [ctx.sender_id]

        # Deduplicate
        seen: set[str] = set()
        unique_ids: list[str] = []
        for uid in user_ids:
            if uid not in seen:
                seen.add(uid)
                unique_ids.append(uid)

        results = []
        for uid in unique_ids:
            user = await _get_or_create_user(ctx, uid)
            beer = await beer_repo.create(
                user_id=user.id,
                group_id=ctx.group_id,
                quantity=count,
                message_id=ctx.message_id,
                split_the_g=0,
                drink_type=dt,
                logged_at=logged_at,
            )
            if beer is None:
                results.append({"user": user.name, "status": "duplicate"})
                continue

            total = await beer_repo.get_user_total_by_type(user.id, ctx.group_id, dt)

            # Auto-reduce debt
            debt_reduced = await debt_repo.reduce_debt(user.id, ctx.group_id, count)
            remaining_debt = 0
            if debt_reduced > 0:
                remaining_debt = await debt_repo.get_debt(user.id, ctx.group_id)

            results.append(
                {
                    "user": user.name,
                    "status": "logged",
                    "count": count,
                    "drink_type": dt.value,
                    "new_total": total,
                    "debt_reduced": debt_reduced,
                    "remaining_debt": remaining_debt,
                }
            )

        return {"results": results}

    async def remove_drinks(count: int, drink_type: str, target_user_id: str | None = None) -> dict:
        """Remove drinks from a user's count.

        Args:
            count: Number of drinks to remove, between 1 and 50.
            drink_type: Type of drink: beer, wine, cocktail, or claw.
            target_user_id: User to remove from. Defaults to the message sender.
        """
        count = max(1, min(50, count))
        dt = DrinkType.from_string(drink_type)
        uid = _validate_user_id(ctx, target_user_id)

        user = await user_repo.get_by_groupme_id(uid)
        if not user:
            return {"error": "User not found", "removed": 0}

        removed = await beer_repo.remove_beers(user.id, ctx.group_id, count, dt)
        new_total = await beer_repo.get_user_total_by_type(user.id, ctx.group_id, dt)

        return {
            "user": user.name,
            "removed": removed,
            "drink_type": dt.value,
            "new_total": new_total,
        }

    async def undo_last_drink(target_user_id: str | None = None) -> dict:
        """Undo the most recent drink entry for a user.

        Args:
            target_user_id: User to undo for. Defaults to the message sender.
        """
        uid = _validate_user_id(ctx, target_user_id)

        user = await user_repo.get_by_groupme_id(uid)
        if not user:
            user = await _get_or_create_user(ctx, uid)

        removed_qty = await beer_repo.delete_last_beer(user.id, ctx.group_id)
        total = await beer_repo.get_user_total(user.id, ctx.group_id)

        return {
            "user": user.name,
            "removed": removed_qty,
            "new_total": total,
        }

    async def log_split_the_g(target_user_id: str | None = None) -> dict:
        """Log a Split the G achievement (Guinness poured to the G level). Also logs 1 beer.

        Args:
            target_user_id: User who split the G. Defaults to the message sender.
        """
        uid = _validate_user_id(ctx, target_user_id)
        user = await _get_or_create_user(ctx, uid)

        beer = await beer_repo.create(
            user_id=user.id,
            group_id=ctx.group_id,
            quantity=1,
            message_id=ctx.message_id,
            split_the_g=1,
            drink_type=DrinkType.BEER,
            logged_at=ctx.sent_at,
        )
        if beer is None:
            return {"user": user.name, "status": "duplicate"}

        beer_total = await beer_repo.get_user_total(user.id, ctx.group_id)
        split_total = await beer_repo.get_user_split_g_total(user.id, ctx.group_id)

        return {
            "user": user.name,
            "status": "logged",
            "beer_total": beer_total,
            "split_total": split_total,
        }

    async def remove_splits(count: int, target_user_id: str | None = None) -> dict:
        """Remove split-the-G counts from a user.

        Args:
            count: Number of splits to remove, between 1 and 20.
            target_user_id: User to remove from. Defaults to the message sender.
        """
        count = max(1, min(20, count))
        uid = _validate_user_id(ctx, target_user_id)

        user = await user_repo.get_by_groupme_id(uid)
        if not user:
            return {"error": "User not found", "removed": 0}

        removed = await beer_repo.remove_splits(user.id, ctx.group_id, count)
        total = await beer_repo.get_user_split_g_total(user.id, ctx.group_id)

        return {"user": user.name, "removed": removed, "new_total": total}

    async def add_debt(target_user_id: str, amount: int) -> dict:
        """Add beer debt to a mentioned user (they owe the group).

        Args:
            target_user_id: The mentioned user who owes beers. Must be a mentioned user.
            amount: Number of beers owed, between 1 and 100.
        """
        amount = max(1, min(100, amount))

        # Debt can only be added to mentioned users, not self
        mentioned_ids = {uid for uid, _ in ctx.mentioned_users}
        if target_user_id not in mentioned_ids:
            return {"error": "Can only add debt to a mentioned user"}

        uid = _validate_user_id(ctx, target_user_id)
        user = await _get_or_create_user(ctx, uid)
        new_total = await debt_repo.add_debt(user.id, ctx.group_id, amount)

        return {"user": user.name, "amount_added": amount, "total_debt": new_total}

    async def forgive_debt(target_user_id: str | None = None, amount: int = 1) -> dict:
        """Forgive (reduce) a user's beer debt without them drinking.

        Args:
            target_user_id: User to forgive. Defaults to the message sender.
            amount: Number of beers to forgive, between 1 and 100.
        """
        amount = max(1, min(100, amount))
        uid = _validate_user_id(ctx, target_user_id)

        user = await user_repo.get_by_groupme_id(uid)
        if not user:
            return {"error": "User not found"}

        current = await debt_repo.get_debt(user.id, ctx.group_id)
        if current <= 0:
            return {"user": user.name, "error": "No debt to forgive"}

        reduced = await debt_repo.reduce_debt(user.id, ctx.group_id, amount)
        remaining = await debt_repo.get_debt(user.id, ctx.group_id)

        return {
            "user": user.name,
            "forgiven": reduced,
            "remaining_debt": remaining,
        }

    async def log_zyn(count: int = 1, target_user_id: str | None = None) -> dict:
        """Log Zyn nicotine pouches (separate from alcoholic drinks).

        Args:
            count: Number of pouches, between 1 and 20.
            target_user_id: User who used them. Defaults to the message sender.
        """
        count = max(1, min(20, count))
        uid = _validate_user_id(ctx, target_user_id)
        user = await _get_or_create_user(ctx, uid)
        logged = await zyn_repo.log(user.id, ctx.group_id, ctx.message_id, count, ctx.sent_at)
        if not logged:
            return {"user": user.name, "error": "Zyn already logged for this message"}
        return {"user": user.name, "logged": count}

    async def remove_zyn(count: int = 1, target_user_id: str | None = None) -> dict:
        """Remove mistakenly logged Zyn pouches from a user's most recent entries.

        Args:
            count: Number of pouches to remove, between 1 and 20.
            target_user_id: User to correct. Defaults to the message sender.
        """
        count = max(1, min(20, count))
        uid = _validate_user_id(ctx, target_user_id)
        user = await user_repo.get_by_groupme_id(uid)
        if not user:
            return {"error": "User not found"}
        removed = await zyn_repo.remove(user.id, ctx.group_id, count)
        return {"user": user.name, "removed": removed}

    # === READ TOOLS ===

    async def get_zyn_stats() -> dict:
        """Get Zyn pouch totals per user (all time, today, this week) for this group."""
        return {"entries": await zyn_repo.stats(ctx.group_id)}

    async def get_leaderboard(drink_type: str | None = None, limit: int = 10) -> dict:
        """Get the drink leaderboard showing top drinkers.

        Args:
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
            limit: Number of users to show, between 1 and 50. Default 10.
        """
        limit = max(1, min(50, limit))
        dt = DrinkType.from_string(drink_type) if drink_type else None

        entries = await beer_repo.get_leaderboard_with_breakdown(ctx.group_id, dt, limit)
        return {
            "filter": dt.value if dt else "all",
            "entries": [
                {"rank": i + 1, "name": name, "total": total, "breakdown": breakdown}
                for i, (name, total, breakdown) in enumerate(entries)
            ],
        }

    async def get_today_stats(drink_type: str | None = None) -> dict:
        """Get drink stats for today (Eastern time).

        Args:
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
        """
        dt = DrinkType.from_string(drink_type) if drink_type else None
        now = datetime.now(EASTERN)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        stats = await beer_repo.get_group_stats(ctx.group_id, since=start, drink_type=dt)

        return {
            "period": "today",
            "filter": dt.value if dt else "all",
            **_summary(stats),
        }

    async def get_week_stats(drink_type: str | None = None) -> dict:
        """Get drink stats for this week (Monday-Sunday, Eastern time).

        Args:
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
        """
        dt = DrinkType.from_string(drink_type) if drink_type else None
        now = datetime.now(EASTERN)
        start = now - timedelta(days=now.weekday())
        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        stats = await beer_repo.get_group_stats(ctx.group_id, since=start, drink_type=dt)

        return {
            "period": "this_week",
            "filter": dt.value if dt else "all",
            **_summary(stats),
        }

    async def get_recent_drinks(
        since: str | None = None,
        until: str | None = None,
        drink_type: str | None = None,
        target_user_id: str | None = None,
    ) -> dict:
        """Get drink stats for a custom time range.
        Use for questions about 'last N days', 'yesterday', a specific date, etc.
        Do NOT use get_today_stats or get_week_stats for these — use this tool instead.

        Args:
            since: Start of the time range as an ISO 8601 timestamp in Eastern time,
                e.g. '2026-02-07T00:00:00'. Defaults to 7 days ago at midnight.
            until: End of the time range (exclusive) as an ISO 8601 timestamp in
                Eastern time, e.g. '2026-02-08T00:00:00'. Defaults to now.
                For a single day like 'Feb 7', set since to midnight and until to
                the next midnight.
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
            target_user_id: Specific user to query, or null for the whole group.
        """
        dt = DrinkType.from_string(drink_type) if drink_type else None
        now = datetime.now(EASTERN)

        if since:
            since_dt = datetime.fromisoformat(since).replace(tzinfo=EASTERN)
        else:
            since_dt = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)

        until_dt = None
        if until:
            until_dt = datetime.fromisoformat(until).replace(tzinfo=EASTERN)

        logger.info(
            "get_recent_drinks: since=%s until=%s type=%s user=%s",
            since_dt.isoformat(),
            until_dt.isoformat() if until_dt else "now",
            drink_type,
            target_user_id,
        )

        stats = await beer_repo.get_group_stats(
            ctx.group_id, since=since_dt, until=until_dt, drink_type=dt
        )

        if target_user_id:
            uid = _validate_user_id(ctx, target_user_id)
            user = await _get_or_create_user(ctx, uid)
            user_stat = next((u for u in stats.user_stats if u.user_id == user.id), None)
            return {
                "since": since_dt.isoformat(),
                "until": until_dt.isoformat() if until_dt else "now",
                "filter": dt.value if dt else "all",
                "user": user.name,
                "total": user_stat.total_beers if user_stat else 0,
            }

        return {
            "since": since_dt.isoformat(),
            "until": until_dt.isoformat() if until_dt else "now",
            "filter": dt.value if dt else "all",
            **_summary(stats),
        }

    async def get_user_stats(target_user_id: str | None = None) -> dict:
        """Get detailed stats for a specific user.

        Args:
            target_user_id: User to get stats for. Defaults to the message sender.
        """
        uid = _validate_user_id(ctx, target_user_id)
        user = await _get_or_create_user(ctx, uid)

        now = datetime.now(EASTERN)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_week = start_of_day - timedelta(days=now.weekday())
        summary = await beer_repo.get_user_summary(
            user.id, ctx.group_id, start_of_day, start_of_week
        )
        last = summary.pop("last_drink_at")
        return {"user": user.name, **summary, "last_drink_at": last.isoformat() if last else None}

    async def get_group_stats() -> dict:
        """Get all-time stats for the entire group."""
        stats = await beer_repo.get_group_stats(ctx.group_id)

        return _summary(stats)

    async def get_daily_records(
        drink_type: str | None = None, target_user_id: str | None = None
    ) -> dict:
        """Get single-day drink records (Eastern days): the group's busiest day ever, the biggest
        single days by one person, and one person's personal best day.

        Args:
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
            target_user_id: Whose personal best day to include. Defaults to the message sender.
        """
        dt = DrinkType.from_string(drink_type) if drink_type else None
        uid = _validate_user_id(ctx, target_user_id)
        user = await _get_or_create_user(ctx, uid)
        records = await beer_repo.get_daily_records(ctx.group_id, dt, user.id)
        return {
            "filter": dt.value if dt else "all",
            "user": user.name,
            **records,
        }

    async def get_debt_leaderboard() -> dict:
        """Get the debt leaderboard showing who owes the most beers."""
        entries = await debt_repo.get_debt_leaderboard(ctx.group_id)

        return {
            "entries": [{"name": e.name, "amount": e.amount} for e in entries],
        }

    async def get_split_g_leaderboard() -> dict:
        """Get the Split the G leaderboard showing who has the most Guinness splits."""
        stats = await beer_repo.get_split_g_stats(ctx.group_id)

        return {
            "total_splits": stats.total_splits,
            "entries": [{"name": u.name, "splits": u.split_the_g_count} for u in stats.user_stats],
        }

    async def get_million_countdown(drink_type: str | None = None) -> dict:
        """Get the countdown to 1 million drinks with pace projections.

        Args:
            drink_type: Filter by type (beer, wine, cocktail, claw), or null for all.
        """
        dt = DrinkType.from_string(drink_type) if drink_type else None
        goal = 1_000_000

        total = await beer_repo.get_group_total_by_type(ctx.group_id, dt)
        beers_7d, days_7d = await beer_repo.get_rate_stats(ctx.group_id, days=7, drink_type=dt)
        beers_30d, days_30d = await beer_repo.get_rate_stats(ctx.group_id, days=30, drink_type=dt)

        remaining = goal - total
        result: dict = {
            "filter": dt.value if dt else "all",
            "total": total,
            "goal": goal,
            "remaining": max(0, remaining),
        }

        if days_7d > 0 and beers_7d > 0:
            rate_7d = beers_7d / days_7d
            result["pace_7d"] = round(rate_7d, 1)
            result["days_at_7d_pace"] = round(remaining / rate_7d)

        if days_30d > 0 and beers_30d > 0:
            rate_30d = beers_30d / days_30d
            result["pace_30d"] = round(rate_30d, 1)
            result["days_at_30d_pace"] = round(remaining / rate_30d)
            target_date = datetime.now(EASTERN) + timedelta(days=remaining / rate_30d)
            result["target_date"] = target_date.strftime("%B %d, %Y")

        return result

    async def reply(message: str) -> dict:
        """Send a reply to the group chat. You MUST call this to respond.
        If you have nothing to say, don't call this tool.

        Args:
            message: Your reply message.
        """
        if not message.strip():
            raise ValueError("Empty message. To stay silent, don't call reply.")
        ctx.reply_text = message
        return {"status": "queued"}

    async def hand_to_beerdev() -> dict:
        """This message is for beerdev (questions about the bot, its costs or health, feature or
        bug requests, anything Beerius can't do). beerdev answers it, so don't reply."""
        ctx.handed_off = True
        return {"status": "beerdev answers it"}

    tools = [
        # Write tools
        log_drinks,
        remove_drinks,
        undo_last_drink,
        log_split_the_g,
        remove_splits,
        add_debt,
        forgive_debt,
        log_zyn,
        remove_zyn,
        # Read tools
        get_leaderboard,
        get_today_stats,
        get_week_stats,
        get_recent_drinks,
        get_user_stats,
        get_group_stats,
        get_daily_records,
        get_debt_leaderboard,
        get_split_g_leaderboard,
        get_million_countdown,
        get_zyn_stats,
        # Meta tools
        reply,
    ]
    if ctx.may_hand_off:
        tools.append(hand_to_beerdev)
    return audit(tools, ctx)


def audit(tools: list, ctx: ToolContext | None = None) -> list:
    """Inside a message's execution, run each tool call in its own savepoint and record it in the
    message's trace. Bad model input (ValueError) undoes only that call and goes back to the model
    as an error it can fix; anything else fails the message, which then retries. Any call but
    reply marks ctx.tools_called: Beerius always sends a reply that used tools."""
    scope = execution_scope.get()
    if scope is None:
        return tools

    def audited(tool):
        @wraps(tool)
        async def invoke(*args, **kwargs):
            if ctx is not None and tool.__name__ != "reply":
                ctx.tools_called = True
            try:
                bound = inspect.signature(tool).bind(*args, **kwargs)
                bound.apply_defaults()
                # One savepoint per call: bad model input (ValueError) undoes only this tool and
                # goes back to the model as an error it can fix, instead of failing the message.
                async with scope.connection.transaction():
                    result = await tool(*args, **kwargs)
            except ValueError as exc:
                result = {"error": str(exc)}
            except BaseException:
                scope.failed = True
                raise
            scope.tools.append(
                {"name": tool.__name__, "arguments": bound.arguments, "result": result}
            )
            return result

        return invoke

    return [audited(tool) for tool in tools]
