"""Explicit owner handoff between private guild replies and an expiring DM session."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING

import discord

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
    turns = await client.store.recent_admin(client.settings.owner_id, conversation, limit=2)
    context = "\n".join(t["content"][:650] for t in turns)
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
