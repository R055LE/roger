"""Single-member timeout proposals bound to the exact preview shown to the owner."""

from datetime import UTC, datetime, timedelta

import discord

from roger.tools.context import ToolContext
from roger.tools.guard import GuardError
from roger.tools.schemas import RemoveTimeoutArgs, TimeoutMemberArgs


def status(guild: discord.Guild | None) -> str:
    enabled = guild and guild.me and guild.me.guild_permissions.moderate_members
    return "Timeouts: available" if enabled else "Timeouts: missing Moderate Members"


async def _check(
    guild: discord.Guild, args: RemoveTimeoutArgs, ctx: ToolContext | None,
) -> tuple[discord.Member, tuple]:
    uid = int(args.member)
    if uid in (guild.owner_id, guild.me.id) or (ctx and uid == ctx.settings.owner_id):
        raise GuardError("Can't moderate the owner or Roger.")
    try:
        edited = None
        if args.evidence:
            from roger.review import Query, readable_channel

            server, channel, message = map(int, args.evidence.split("/")[-3:])
            if server != guild.id or not ctx:
                raise GuardError("Evidence must be from this server.")
            source = await readable_channel(ctx.client, Query(channel))
            item = await source.fetch_message(message)
            if item.author.id != uid:
                raise GuardError("Evidence author doesn't match this member.")
            edited = item.edited_at
        target = await guild.fetch_member(uid)
        bot = await guild.fetch_member(guild.me.id)
    except discord.DiscordException as exc:
        raise GuardError("Can't verify member or evidence access. Check Discord.") from exc
    if not bot.guild_permissions.moderate_members:
        raise GuardError("Roger needs Moderate Members.")
    if target.bot or target.guild_permissions.administrator or target.top_role >= bot.top_role:
        raise GuardError("Bots, administrators and members at or above Roger are protected.")
    current = target.timed_out_until if target.is_timed_out() else None
    if not isinstance(args, TimeoutMemberArgs) and current is None:
        raise GuardError("This member has no active timeout.")
    return target, (guild.id, target.id, target.display_name, current, args.model_dump(), edited)


async def preview(
    guild: discord.Guild, args: RemoveTimeoutArgs, ctx: ToolContext | None,
) -> str:
    target, state = await _check(guild, args, ctx)
    until = None
    change = "Lift timeout"
    if isinstance(args, TimeoutMemberArgs):
        until = datetime.now(UTC) + timedelta(minutes=args.minutes)
        change = f"Timeout for {args.minutes} minutes, until {until.isoformat(timespec='seconds')}"
    args._preview = (state, until)
    name = "".join(c for c in target.display_name if c.isprintable())
    text = (
        f"{change}\nMember: {target.id} ({name})\nCurrent expiry: {state[3] or 'none'}\n"
        f"Reason: {args.reason}\nEvidence: {args.evidence or 'none'}"
    )
    return text.replace("`", "'")


async def apply_timeout(
    guild: discord.Guild, args: RemoveTimeoutArgs, ctx: ToolContext | None = None,
) -> dict:
    if args._preview is None:
        raise GuardError("Fresh timeout confirmation required.")
    expected, until = args._preview
    args._preview = None
    target, state = await _check(guild, args, ctx)
    if state != expected or (until and until <= datetime.now(UTC)):
        raise GuardError("Proposal expired or Discord state changed. Request a new preview.")
    try:
        await target.timeout(until, reason=f"Roger · {args.reason}")
    except (discord.Forbidden, discord.NotFound) as exc:
        raise GuardError("Discord refused the timeout change. Recheck permissions.") from exc
    return {"member_id": target.id, "timeout_until": until.isoformat() if until else None}
