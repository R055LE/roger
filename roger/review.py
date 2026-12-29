"""Owner-only history reads. Message bodies never cross into the tool loop."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import discord
from pydantic import ValidationError

from roger.conversations import OwnerView, show_task
from roger.tools.guard import GuardError
from roger.tools.schemas import RemoveTimeoutArgs, TimeoutMemberArgs

SCAN = 100
PAGE = 10


def access_status(client: Any) -> str:
    flags = client.application_flags
    enabled = flags.gateway_message_content or flags.gateway_message_content_limited
    return ("History review: on demand, subject to channel access" if enabled
            else "History review: unavailable (app Message Content access missing)")


def day(value: str | None, zone: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=ZoneInfo(zone))
    except ValueError as exc:
        raise GuardError(f"Use YYYY-MM-DD in {zone}.") from exc


@dataclass(frozen=True)
class Query:
    channel: int
    member: int | None = None
    keyword: str | None = None
    start: datetime | None = None
    end: datetime | None = None


async def readable_channel(client: Any, query: Query) -> discord.TextChannel | discord.Thread:
    guild = client.get_guild(client.settings.guild_id)
    if guild is None:
        raise GuardError("Server unavailable.")
    flags = (await client.application_info()).flags
    if not (flags.gateway_message_content or flags.gateway_message_content_limited):
        raise GuardError("Message text unavailable. Check app Message Content access.")
    channel = await guild.fetch_channel(query.channel)
    if (not isinstance(channel, (discord.TextChannel, discord.Thread))
            or channel.guild.id != guild.id):
        raise GuardError("Choose a text channel or thread in this server.")
    thread = isinstance(channel, discord.Thread)
    parent = await guild.fetch_channel(channel.parent_id) if thread else channel
    for user_id in (client.settings.owner_id, client.user.id):
        member = await guild.fetch_member(user_id)
        permissions = parent.permissions_for(member)
        if not (permissions.view_channel and permissions.read_message_history):
            raise GuardError("Both you and Roger need View Channel and Read Message History.")
        if thread and channel.is_private() and not permissions.manage_threads:
            await channel.fetch_member(user_id)
    return channel


def page_embed(messages: list, scanned: int, *, context: bool = False) -> discord.Embed:
    embed = discord.Embed(title="Surrounding messages" if context else "Private history review")
    for message in messages:
        author = discord.utils.escape_markdown(message.author.display_name)[:70]
        text = discord.utils.escape_markdown(message.content)[:300] or "(no text available)"
        embed.add_field(
            name=f"{author} · {message.author.id}",
            value=f"<t:{int(message.created_at.timestamp())}:f> · "
                  f"[Open message]({message.jump_url})\n{text}",
            inline=False,
        )
    if not messages:
        embed.description = "No matches in this page." if scanned else "No messages in this range."
    note = " · Partial, continue to scan" if scanned == SCAN or len(messages) == PAGE else ""
    embed.set_footer(text=f"Scanned {scanned} · Showing {len(messages)}{note}")
    return embed


async def scan(channel: Any, query: Query, cursor: int | None, newer: bool) -> tuple:
    boundary = discord.Object(id=cursor) if cursor else None
    matches = []
    scanned = []
    async for message in channel.history(
        limit=SCAN, oldest_first=newer,
        before=query.end if newer else boundary or query.end,
        after=boundary if newer else query.start,
    ):
        scanned.append(message.id)
        if query.member and message.author.id != query.member:
            continue
        if query.keyword and query.keyword.casefold() not in message.content.casefold():
            continue
        matches.append(message)
        if len(matches) == PAGE:
            break
    if newer:
        matches.reverse()
        scanned.reverse()
    return matches, scanned


class Browser(OwnerView):
    def __init__(self, client: Any, query: Query, matches: list, scanned: list[int], *,
                 cursor: int | None, newer: bool):
        super().__init__(client)
        self.query = query
        # The history API excludes the cursor. Allow returning from an empty last page.
        self.first = scanned[0] if scanned else (cursor or 1) - 1
        self.last = scanned[-1] if scanned else (cursor or 0) + 1
        partial = len(scanned) == SCAN or len(matches) == PAGE
        self.older.disabled = not (partial if not newer else cursor)
        self.newer.disabled = not (partial if newer else cursor)
        if not matches:
            self.remove_item(self.pick)
        for index, message in enumerate(matches, 1):
            self.pick.add_option(label=f"{index}. User {message.author.id}", value=str(message.id))

    @discord.ui.button(label="Older")
    async def older(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await browse(self.client, interaction, self.query, cursor=self.last)

    @discord.ui.button(label="Newer")
    async def newer(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await browse(self.client, interaction, self.query, cursor=self.first, newer=True)

    @discord.ui.select(placeholder="Inspect a message in context")
    async def pick(self, interaction: discord.Interaction, item: discord.ui.Select) -> None:
        await browse(self.client, interaction, self.query, around=int(item.values[0]))


class Evidence(OwnerView):
    def __init__(self, client: Any, query: Query, message: int, author: int):
        super().__init__(client)
        self.query = query
        self.message = message
        self.author = author

    async def source(self) -> str:
        channel = await readable_channel(self.client, self.query)
        message = await channel.fetch_message(self.message)
        if message.author.id != self.author:
            raise GuardError("Author changed.")
        return message.jump_url

    @discord.ui.select(
        placeholder="Moderate this author",
        options=[
            discord.SelectOption(label=label, value=value)
            for label, value in [("10 minutes", "10"), ("1 hour", "60"), ("1 day", "1440"),
                                 ("Custom timeout", "custom"), ("Lift timeout", "lift")]
        ],
    )
    async def moderate(self, interaction: discord.Interaction, item: discord.ui.Select) -> None:
        await interaction.response.send_modal(Moderate(self, item.values[0]))

    @discord.ui.button(label="Save evidence to new task")
    async def save(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            url = await self.source()
        except (GuardError, discord.DiscordException):
            await interaction.followup.send("Message deleted or inaccessible.", ephemeral=True)
            return
        key = uuid.uuid4().hex
        await self.client.work.ensure(key, f"Review message from member {self.author}")
        await self.client.work.update(key, state="open", notes=url)
        await show_task(self.client, interaction, key)


class Moderate(discord.ui.Modal, title="Review member timeout"):
    def __init__(self, evidence: Evidence, preset: str):
        super().__init__(timeout=300)
        self.evidence = evidence
        self.minutes = None
        if preset != "lift":
            self.minutes = discord.ui.TextInput(
                default=None if preset == "custom" else preset, max_length=5,
            )
            self.add_item(discord.ui.Label(text="Minutes (1 to 40320)", component=self.minutes))
        self.reason = discord.ui.TextInput(max_length=300)
        self.add_item(discord.ui.Label(text="Reason for Discord audit log", component=self.reason))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        client = self.evidence.client
        if not await self.evidence.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            fields = dict(member=str(self.evidence.author), reason=self.reason.value,
                          evidence=await self.evidence.source())
            if self.minutes is None:
                args = RemoveTimeoutArgs(**fields)
            else:
                args = TimeoutMemberArgs(**fields, minutes=int(self.minutes.value))
        except (ValidationError, ValueError):
            await interaction.followup.send(
                "Use 1 to 40320 whole minutes and a one-line reason.", ephemeral=True,
            )
            return
        except (GuardError, discord.DiscordException):
            await interaction.followup.send("Message deleted or inaccessible.", ephemeral=True)
            return
        await client.moderate(interaction, args)


async def browse(client: Any, interaction: discord.Interaction, query: Query, *,
                 cursor: int | None = None, newer: bool = False, around: int | None = None) -> None:
    if (interaction.user.id != client.settings.owner_id
            or interaction.guild_id != client.settings.guild_id):
        await interaction.response.send_message("Owner only.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        if query.start and query.end and query.start >= query.end:
            raise GuardError("The end date must be after the start date.")
        channel = await readable_channel(client, query)
        if around:
            messages = [m async for m in channel.history(limit=9, around=discord.Object(id=around))]
            selected = next((m for m in messages if m.id == around), None)
            if selected is None:
                raise GuardError("Selected message deleted or unavailable.")
            view = Evidence(client, query, around, selected.author.id)
            embed = page_embed(messages, len(messages), context=True)
            embed.description = f"[Selected message]({selected.jump_url}) · author {view.author}"
        else:
            messages, scanned = await scan(channel, query, cursor, newer)
            view = Browser(client, query, messages, scanned, cursor=cursor, newer=newer)
            embed = page_embed(messages, len(scanned))
        await interaction.followup.send(
            embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    except GuardError as exc:
        error = str(exc)
    except discord.NotFound:
        error = "Channel, thread or member unavailable. Check private thread access."
    except discord.Forbidden:
        error = "Discord denied access. Check channel history and private thread permissions."
    except discord.DiscordException:
        error = "Discord could not load this page. Try again later."
    await interaction.followup.send(error, ephemeral=True)
