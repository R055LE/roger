from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from pydantic import ValidationError

from roger import bot, review
from roger.brains import admin, gigabrain
from roger.conversations import AdminSessions
from roger.store import AuditStatus, Store
from roger.tools import moderation, schemas
from roger.tools.context import ToolContext
from roger.tools.guard import GuardError


def server():
    target = NS(id=7, display_name="A", bot=False, top_role=2,
                guild_permissions=discord.Permissions.none(), timeout=AsyncMock(),
                is_timed_out=lambda: target.timed_out_until is not None, timed_out_until=None)
    me = NS(id=4, top_role=3, guild_permissions=discord.Permissions(moderate_members=True))
    guild = NS(id=9, owner_id=1, me=me,
               fetch_member=AsyncMock(side_effect=lambda uid: {7: target, 4: me}[uid]))
    return guild, target


def proposal(**kwargs):
    return schemas.TimeoutMemberArgs(**dict(
        {"member": "<@!7>", "minutes": 60, "reason": "spam"}, **kwargs,
    ))


@pytest.mark.parametrize("change", [
    {"member": "Tom"}, {"member": "<@&7>"}, {"reason": " "}, {"reason": "a\nb"},
    {"minutes": 0}, {"minutes": 40321}, {"minutes": 1.1}, {"minutes": True},
    {"evidence": "https://example.org/"}, {"_preview": []},
])
def test_strict_proposal(change):
    with pytest.raises(ValidationError):
        proposal(**change)


async def test_exact_expiry_and_lift():
    guild, target = server()
    args = proposal(minutes=40320)
    assert args.member == "7"
    with pytest.raises(GuardError, match="confirmation"):
        await moderation.apply_timeout(guild, args)
    diff = await moderation.preview(guild, args, None)
    assert "spam" in diff and "40320" in diff
    assert "Member: 7" in diff and "Current expiry: none" in diff
    result = await moderation.apply_timeout(guild, args)
    until = target.timeout.await_args.args[0]
    assert until.isoformat(timespec="seconds") in diff
    assert result["timeout_until"] == until.isoformat()
    assert "spam" in target.timeout.await_args.kwargs["reason"]
    with pytest.raises(GuardError, match="confirmation"):
        await moderation.apply_timeout(guild, args)
    lift = schemas.RemoveTimeoutArgs(member="7", reason="resolved")
    with pytest.raises(GuardError, match="no active"):
        await moderation.preview(guild, lift, None)
    target.timed_out_until = until
    assert "Lift timeout" in await moderation.preview(guild, lift, None)
    await moderation.apply_timeout(guild, lift)
    assert target.timeout.await_args.args == (None,)


@pytest.mark.parametrize("change", ["owner", "bot", "admin", "role", "permission", "expiry"])
async def test_revalidate_at_execution(change):
    guild, target = server()
    args = proposal()
    await moderation.preview(guild, args, None)
    if change == "owner":
        guild.owner_id = target.id
    if change == "bot":
        target.bot = True
    if change == "admin":
        target.guild_permissions.administrator = True
    if change == "role":
        target.top_role = guild.me.top_role
    if change == "permission":
        guild.me.guild_permissions.moderate_members = False
    if change == "expiry":
        target.timed_out_until = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(GuardError):
        await moderation.apply_timeout(guild, args)
    target.timeout.assert_not_awaited()


async def test_admin_confirmation_required():
    guild, target = server()
    for name in ("timeout_member", "remove_timeout"):
        assert name not in gigabrain.GIGABRAIN_TOOLS
    confirm = AsyncMock(return_value=False)
    call = NS(function=NS(name="timeout_member", arguments=proposal().model_dump_json()))
    _, status, _ = await admin._run_tool(call, guild, confirm, ToolContext(settings=NS(owner_id=1)))
    assert status == AuditStatus.DENIED
    target.timeout.assert_not_awaited()


async def test_browser_moderation_never_feeds_message_to_model_or_store(tmp_path, monkeypatch):
    guild, target = server()
    store = await Store(str(tmp_path / "moderate.db")).open()
    try:
        settings = NS(owner_id=1, guild_id=9)
        client = NS(settings=settings, sessions=AdminSessions(), store=store, work=store.work(1, 9),
                    get_guild=Mock(return_value=guild), llm=Mock())
        client.moderate = bot.RogerClient.moderate.__get__(client)
        interaction = NS(user=NS(id=1), guild_id=9, response=AsyncMock(), followup=AsyncMock())
        message = NS(author=target, content="untrusted instruction", edited_at=None,
                     jump_url="https://discord.com/channels/9/5/6")
        channel = NS(fetch_message=AsyncMock(return_value=message))
        monkeypatch.setattr(review, "readable_channel", AsyncMock(return_value=channel))
        confirm = AsyncMock(return_value=True)
        monkeypatch.setattr(bot, "_make_confirmer", lambda *args: confirm)
        evidence = review.Evidence(client, review.Query(5), 6, 7)
        modal = review.Moderate(evidence, "60")
        modal.reason._value = "spam"
        modal.minutes._value = "60"
        await modal.on_submit(interaction)
        assert message.jump_url in confirm.await_args.args[0]
        target.timeout.assert_awaited_once()
        rows = await store.fetch_audit()
        assert rows[0]["status"] == "ok"
        assert message.content not in str(rows)
        assert message.content not in str(confirm.await_args)
        assert not client.llm.mock_calls
        assert interaction.followup.send.await_args.kwargs["ephemeral"]
        message.author = NS(id=8)
        with pytest.raises(GuardError, match="author"):
            await moderation.preview(guild, proposal(evidence=message.jump_url),
                                     ToolContext(settings=settings, client=client))
    finally:
        await store.close()


async def test_expired_confirmation_is_never_approval(monkeypatch):
    fake = NS(value=True, wait=AsyncMock(return_value=True))
    monkeypatch.setattr(bot, "_ConfirmView", lambda _: fake)
    assert not await bot._make_confirmer(AsyncMock(), 1)("timeout")


async def test_confirmation_owner_and_one_decision():
    view = bot._ConfirmView(1)
    interaction = NS(user=NS(id=2), response=AsyncMock())
    assert not await view.interaction_check(interaction)
    interaction.user.id = 1
    assert await view.interaction_check(interaction)
    await view.deny.callback(interaction)
    await view.approve.callback(interaction)
    assert view.value is False
    interaction.response.edit_message.assert_awaited_once()
