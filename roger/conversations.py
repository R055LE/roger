"""Explicit owner handoff between private guild replies and an expiring DM session."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import discord

from roger.tools.guard import GuardError
from roger.work import reminder_time

if TYPE_CHECKING:
    from roger.bot import RogerClient

IDLE_SECONDS = 30 * 60


class AdminSessions:
    def __init__(self) -> None:
        # One owner can switch conversations from two different Discord surfaces.
        self.lock = asyncio.Lock()
        self.active: str | None = None
        self.deadline = 0.0

    def enter(self, conversation: str) -> None:
        self.active = conversation
        self.deadline = time.monotonic() + IDLE_SECONDS

    def current(self) -> str | None:
        if time.monotonic() >= self.deadline:
            self.active = None
        return self.active


async def channel_conversation(client: RogerClient, channel: int, *, new: bool = False) -> str:
    key = f"admin:{client.settings.guild_id}:{client.settings.owner_id}:{channel}"
    if not new and (existing := await client.store.get_meta(key)):
        return existing
    conversation = uuid.uuid4().hex
    await client.store.set_meta(key, conversation)
    return conversation


class OwnerView(discord.ui.View):
    def __init__(self, client: RogerClient, *, timeout: float | None = 900):
        super().__init__(timeout=timeout)
        self.client = client

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        settings = self.client.settings
        if (interaction.user.id != settings.owner_id
                or interaction.guild_id not in (settings.guild_id, None)):
            await interaction.response.send_message("Owner only.", ephemeral=True)
            return False
        return True


class ConversationView(OwnerView):
    def __init__(self, client: RogerClient, conversation: str, *, dm: bool = False):
        super().__init__(client, timeout=IDLE_SECONDS if dm else 900)
        self.conversation = conversation
        if dm:
            self.resume.label = "Resume"
            self.remove_item(self.review)
        else:
            self.remove_item(self.exit_mode)

    @discord.ui.button(label="Continue in DM", style=discord.ButtonStyle.primary)
    async def resume(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        async with self.client.sessions.lock:
            await enter_dm(self.client, interaction, self.conversation)

    @discord.ui.button(label="New conversation")
    async def new(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        async with self.client.sessions.lock:
            if interaction.guild_id is None:
                await enter_dm(self.client, interaction, uuid.uuid4().hex)
                return
            key = await channel_conversation(self.client, interaction.channel_id, new=True)
            await interaction.followup.send(
                "Fresh conversation. Use /roger here or continue privately.",
                ephemeral=True, view=ConversationView(self.client, key),
            )

    @discord.ui.button(label="Review here")
    async def review(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        from roger.review import Query, browse

        await browse(self.client, interaction, Query(interaction.channel_id))

    @discord.ui.button(label="Save task")
    async def save(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.client.sessions.lock:
            try:
                await self.client.work.ensure(self.conversation, "Admin follow-up")
                await self.client.work.update(self.conversation, state="open")
            except GuardError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            await show_task(self.client, interaction, self.conversation)

    @discord.ui.button(label="Remind me")
    async def remind(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        try:
            await self.client.work.ensure(self.conversation, "Admin follow-up")
        except GuardError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_modal(Remind(self.client, self.conversation))

    @discord.ui.button(label="Exit admin mode")
    async def exit_mode(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        sessions = self.client.sessions
        if sessions.active == self.conversation:
            sessions.active = None
        await interaction.response.send_message(
            "This conversation is inactive. Use /roger to return.", ephemeral=True,
        )


async def enter_dm(
    client: RogerClient, interaction: discord.Interaction, conversation: str,
) -> None:
    row = await client.work.get(conversation)
    if row and row["state"] in ("complete", "cancelled"):
        await interaction.followup.send("Task closed. Start a new conversation.", ephemeral=True)
        return
    turns = await client.store.recent_admin(client.settings.owner_id, conversation, limit=2)
    context = "\n".join(t["content"][:650] for t in turns)
    if row and row["state"] in ("open", "running"):
        context = f"{row['objective']}\n{row['notes']}\n{row['progress'] or context}"[:1750]
    try:
        await interaction.user.send(
            "**Admin mode** · Reply here to manage the server. "
            "After 30 minutes idle, DMs return to ordinary chat.\n" + context,
            view=ConversationView(client, conversation, dm=True),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        await interaction.followup.send("Couldn't open your DMs. Use /roger here.", ephemeral=True)
        return
    client.sessions.enter(conversation)
    await interaction.followup.send("Admin mode is active in DMs.", ephemeral=True)


class TaskList(OwnerView):
    def __init__(self, client: RogerClient, rows: list[dict], offset: int = 0):
        super().__init__(client)
        self.rows = rows
        self.offset = offset
        self.previous.disabled = offset == 0
        self.more.disabled = offset + 10 >= len(rows)
        for row in rows[offset:offset + 10]:
            when = ""
            if row["due"]:
                date = datetime.fromtimestamp(row["due"], ZoneInfo(client.settings.tz))
                when = f"{date:%Y-%m-%d %H:%M} · {row['delivery']}"
            self.choose.add_option(
                label=row["objective"][:95], value=row["conversation"],
                description=when or "No reminder",
            )

    @discord.ui.select(placeholder="Open a saved task")
    async def choose(self, interaction: discord.Interaction, item: discord.ui.Select) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await show_task(self.client, interaction, item.values[0])

    @discord.ui.button(label="Previous")
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(view=TaskList(self.client, self.rows,
                                                              self.offset - 10))

    @discord.ui.button(label="More")
    async def more(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(view=TaskList(self.client, self.rows,
                                                              self.offset + 10))


async def show_tasks(client: RogerClient, send, rows: list[dict]) -> None:
    if rows:
        await send(f"**Open tasks** · {len(rows)}", view=TaskList(client, rows))
    else:
        await send("No open tasks.")


async def show_task(client: RogerClient, interaction: discord.Interaction, key: str) -> None:
    row = await client.work.get(key)
    if not row or row["state"] not in ("open", "running"):
        await interaction.followup.send("Task is no longer open.", ephemeral=True)
        return
    text = f"**{row['objective']}**\n{row['notes']}\n{row['progress']}"
    if row["due"]:
        text += f"\nReminder <t:{row['due']}:f> · {row['delivery']}"
    await interaction.followup.send(
        text[:2000], view=TaskView(client, key), ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class TaskView(OwnerView):
    def __init__(self, client: RogerClient, key: str):
        super().__init__(client)
        self.key = key

    @discord.ui.button(label="Resume", style=discord.ButtonStyle.primary)
    async def resume(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.client.sessions.lock:
            await enter_dm(self.client, interaction, self.key)

    @discord.ui.button(label="Remind me")
    async def remind(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(Remind(self.client, self.key))

    async def close_task(self, interaction: discord.Interaction, state: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.client.sessions.lock:
            try:
                await self.client.work.update(self.key, state=state, due=None, delivery=None)
            except GuardError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            if self.client.sessions.active == self.key:
                self.client.sessions.active = None
            await interaction.followup.send(f"Task {state}.", ephemeral=True)

    @discord.ui.button(label="Complete")
    async def complete(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.close_task(interaction, "complete")

    @discord.ui.button(label="Cancel task")
    async def cancel_task(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.close_task(interaction, "cancelled")


class Remind(discord.ui.Modal, title="Set or replace reminder"):
    when = discord.ui.TextInput(label="Local time", placeholder="YYYY-MM-DD HH:MM")

    def __init__(self, client: RogerClient, key: str):
        super().__init__(timeout=300)
        self.client = client
        self.key = key
        self.when.placeholder = f"YYYY-MM-DD HH:MM · {client.settings.tz}"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.client.settings.owner_id:
            await interaction.response.send_message("Owner only.", ephemeral=True)
            return
        try:
            due = reminder_time(self.when.value, self.client.settings.tz)
        except GuardError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Set or replace reminder for {self.when.value} {self.client.settings.tz} "
            f"(<t:{due}:F>)?", ephemeral=True, view=Schedule(self.client, self.key, due),
        )


class Schedule(OwnerView):
    def __init__(self, client: RogerClient, key: str, due: int):
        super().__init__(client, timeout=120)
        self.key = key
        self.due = due

    @discord.ui.button(label="Confirm reminder")
    async def approve(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.client.sessions.lock:
            try:
                if self.due <= time.time() or self.is_finished():
                    raise GuardError("Expired. Choose a new time.")
                await self.client.work.update(
                    self.key, state="open", due=self.due, delivery="pending",
                )
                self.stop()
            except GuardError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            await show_task(self.client, interaction, self.key)


class Reminder(OwnerView):
    def __init__(self, client: RogerClient, key: str):
        super().__init__(client, timeout=None)
        self.key = key
        self.resume.custom_id = f"resume:{key}"

    @discord.ui.button(label="Resume", custom_id="resume")
    async def resume(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.client.sessions.lock:
            await enter_dm(self.client, interaction, self.key)


async def deliver_reminders(client: RogerClient) -> None:
    for row in await client.work.outstanding():
        key, due = row["conversation"], row["due"]
        if row["delivery"] != "pending" or not due or due > time.time():
            continue
        async with client.sessions.lock:
            if not await client.work.claim(key, due):
                continue
            try:
                owner = await client.fetch_user(client.settings.owner_id)
                await owner.send(
                    f"**Reminder** · {row['objective']}\nDue <t:{due}:f>",
                    view=Reminder(client, key), allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                await client.work.update(key, delivery="failed")
            else:
                await client.work.update(key, delivery="sent")
