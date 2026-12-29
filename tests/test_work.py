import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from roger.conversations import AdminSessions, TaskList, deliver_reminders
from roger.store import Store
from roger.tools.guard import GuardError
from roger.work import Checkpoint, reminder_time


@pytest.fixture
async def store(tmp_path):
    db = await Store(str(tmp_path / "work.db")).open()
    try:
        yield db
    finally:
        await db.close()


def test_local_reminders():
    assert reminder_time("2099-01-01 10:00", "America/Detroit") == reminder_time(
        "2099-01-01 15:00", "UTC",
    )
    for invalid in ("yesterday", "2000-01-01 00:00", "2099-03-08 02:30", "2099-11-01 01:30"):
        with pytest.raises(GuardError):
            reminder_time(invalid, "America/Detroit")


async def test_interrupted_request_and_receipts_survive_restart(store):
    work = store.work(1, 2)
    task = Checkpoint(work, "a")
    await task.start("create channels")
    sig = await task.before("create_channel", {"name": "media"})
    await task.after(sig, {"id": 42})
    await task.before("post_message", {"channel": "media"})
    await store.close()
    await store.open()
    assert not await store.work(9, 2).outstanding()
    assert not await store.work(1, 3).outstanding()
    work = store.work(1, 2)
    assert len(await work.outstanding()) == 1
    resumed = Checkpoint(work, "a")
    assert "42" in await resumed.start("continue")
    with pytest.raises(GuardError, match="done"):
        await resumed.before("create_channel", {"name": "media"})
    with pytest.raises(GuardError, match="unknown"):
        await resumed.before("post_message", {"channel": "media"})
    await resumed.finish("done")
    draft = Checkpoint(work, "b")
    await draft.start("how many?")
    await draft.finish("ten")
    assert len(await work.outstanding()) == 1
    await store.prune(now=time.time() + 31 * 86400)
    assert not await work.get("b")
    assert await work.get("a")
    await work.update("a", state="complete")
    with pytest.raises(GuardError):
        await resumed.start("continue")
    await store.prune(now=time.time() + 31 * 86400)
    assert not await work.get("a")


async def test_overdue_reminders_no_replay_or_automatic_admin(store):
    work = store.work(1, 2)
    for key in ("a", "b", "c"):
        await work.ensure(key, key)
        await work.update(key, state="open", due=1, delivery="pending")
    await work.update("b", state="cancelled")
    assert await work.claim("c", 1)
    await store.close()
    await store.open()
    work = store.work(1, 2)
    owner = AsyncMock()
    client = SimpleNamespace(
        work=work, sessions=AdminSessions(), settings=SimpleNamespace(owner_id=1, tz="UTC"),
        fetch_user=AsyncMock(return_value=owner),
    )
    await asyncio.gather(deliver_reminders(client), deliver_reminders(client))
    owner.send.assert_awaited_once()
    assert owner.send.await_args.kwargs["view"].is_persistent()
    assert not client.sessions.current()
    assert (await work.get("a"))["delivery"] == "sent"
    assert (await work.get("c"))["delivery"] == "unconfirmed"
    await work.update("a", delivery="pending")
    owner.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason=""), "no")
    await deliver_reminders(client)
    assert (await work.get("a"))["delivery"] == "failed"
    view = TaskList(client, await work.outstanding())
    assert len(view.choose.options) == 2
