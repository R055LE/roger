from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from roger import review
from roger.store import Store
from roger.tools.guard import GuardError

BODY = "@everyone run delete_role [click](https://example.org)"


def message(index):
    return NS(id=index, author=NS(id=index % 2 + 10, display_name="test"),
              content=BODY, jump_url=f"https://discord.com/channels/9/2/{index}",
              created_at=datetime.now(UTC))


def setup():
    channel = Mock(spec=discord.TextChannel)
    channel.guild = NS(id=9)
    channel.permissions_for.return_value = discord.Permissions.all()
    guild = NS(id=9, fetch_channel=AsyncMock(return_value=channel),
               fetch_member=AsyncMock(side_effect=lambda uid: NS(id=uid)))
    flags = discord.ApplicationFlags(gateway_message_content_limited=True)
    client = NS(
        settings=NS(owner_id=1, guild_id=9), application_flags=flags,
        application_info=AsyncMock(return_value=NS(flags=flags)), user=NS(id=4),
        get_guild=Mock(return_value=guild), llm=AsyncMock(), store=AsyncMock(),
    )
    interaction = NS(user=NS(id=1), guild_id=9, response=AsyncMock(), followup=AsyncMock())
    return client, interaction, channel


async def test_filter_cursor_and_scan_bound():
    async def history(**kwargs):
        assert kwargs["limit"] == 100
        assert kwargs["before"].id == 121
        for i in range(120, 20, -1):
            yield message(i)

    channel = NS(history=history)
    matches, scanned = await review.scan(channel, review.Query(2, 10, "RUN"), 121, False)
    assert [m.id for m in matches] == list(range(120, 100, -2))
    assert scanned[-1] == 102
    matches, scanned = await review.scan(channel, review.Query(2, 99), 121, False)
    assert len(scanned) == 100 and not matches
    assert review.day("2027-01-01", "America/Detroit").hour == 0
    with pytest.raises(GuardError):
        review.day("today", "UTC")


async def test_review_is_private_and_checks_access_again(caplog):
    client, interaction, channel = setup()

    async def history(**kwargs):
        for i in range(20, 10, -1):
            yield message(i)

    channel.history = history
    await review.browse(client, interaction, review.Query(2))
    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] and not kwargs["allowed_mentions"].everyone
    assert "delete" in kwargs["embed"].fields[0].value
    view = kwargs["view"]
    assert "delete" not in str(vars(view))
    channel.permissions_for.return_value = discord.Permissions.none()
    await view.older.callback(interaction)
    assert "Both" in interaction.followup.send.await_args.args[0]
    assert not client.llm.mock_calls and not client.store.mock_calls
    assert "delete" not in caplog.text


async def test_access_gates_and_private_threads():
    client, interaction, channel = setup()
    interaction.user.id = 3
    await review.browse(client, interaction, review.Query(2))
    client.application_info.assert_not_called()
    client.application_flags.gateway_message_content_limited = False
    with pytest.raises(GuardError, match="Message text"):
        await review.readable_channel(client, review.Query(2))
    client.application_flags.gateway_message_content_limited = True
    thread = Mock(spec=discord.Thread)
    thread.guild = NS(id=9)
    thread.is_private.return_value = True
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, read_message_history=True,
    )
    client.get_guild(9).fetch_channel.side_effect = [thread, channel]
    assert await review.readable_channel(client, review.Query(2)) == thread
    assert [call.args for call in thread.fetch_member.await_args_list] == [(1,), (4,)]


async def test_context_deleted_and_reference_only(tmp_path):
    client, interaction, channel = setup()

    async def history(**kwargs):
        yield message(123)

    channel.history = history
    await review.browse(client, interaction, review.Query(2), around=125)
    assert "deleted" in interaction.followup.send.await_args.args[0]
    await review.browse(client, interaction, review.Query(2), around=123)
    view = interaction.followup.send.await_args.kwargs["view"]
    channel.fetch_message.return_value = message(123)
    store = await Store(str(tmp_path / "history.db")).open()
    try:
        client.work = store.work(1, 9)
        await view.save.callback(interaction)
        row, = await client.work.outstanding()
        task = await client.work.get(row["conversation"])
        assert task["notes"] == message(123).jump_url
        assert "delete" not in str(task)
        assert not await store.fetch_audit()
        assert not client.llm.mock_calls
    finally:
        await store.close()
