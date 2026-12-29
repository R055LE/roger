"""Dispatch routing — the owner gate and message classification, exercised with fakes."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from roger import bot
from roger.bot import Route, _JsonFormatter, _missing_permissions, classify_message
from roger.conversations import AdminSessions, ConversationView
from roger.request_context import current_request_id, request_context

BOT = 111
OWNER = 222
OTHER = 333

_IN_GUILD = SimpleNamespace(id=9)


def msg(author_id, content, *, guild=_IN_GUILD, mentions=()):
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id),
        content=content,
        guild=guild,
        mentions=[SimpleNamespace(id=m) for m in mentions],
    )


def route(message):
    return classify_message(
        message,
        bot_user_id=BOT,
        guild_id=_IN_GUILD.id,
    )


def test_ignores_own_messages():
    assert route(msg(BOT, "hello there")) is Route.IGNORE


def test_ignores_empty_content():
    # e.g. a reply to Roger without a ping: no message_content intent -> blank body.
    assert route(msg(OTHER, "   ", guild=None)) is Route.IGNORE


def test_owner_dm_goes_to_ambient():
    assert route(msg(OWNER, "make a channel", guild=None)) is Route.AMBIENT_DM


def test_nonowner_dm_goes_to_ambient():
    assert route(msg(OTHER, "hi roger", guild=None)) is Route.AMBIENT_DM


def test_nonowner_guild_mention_goes_to_ambient():
    assert route(msg(OTHER, "hey roger", mentions=[BOT])) is Route.AMBIENT_MENTION


def test_owner_guild_mention_goes_to_ambient():
    assert route(msg(OWNER, "roger make a channel", mentions=[BOT])) is Route.AMBIENT_MENTION


def test_owner_mention_in_another_guild_is_ignored():
    assert (
        route(msg(OWNER, "roger make a channel", guild=SimpleNamespace(id=10), mentions=[BOT]))
        is Route.IGNORE
    )


def test_nonowner_mention_in_another_guild_is_ignored():
    assert (
        route(msg(OTHER, "hey roger", guild=SimpleNamespace(id=10), mentions=[BOT])) is Route.IGNORE
    )


def test_guild_message_without_mention_is_ignored():
    assert route(msg(OTHER, "just chatting", mentions=[])) is Route.IGNORE


def test_owner_gets_no_special_treatment_in_guild_without_mention():
    assert route(msg(OWNER, "talking in a channel", mentions=[])) is Route.IGNORE


@pytest.mark.parametrize(
    ("guild", "content", "mentions"),
    [(None, "hello", ()), (_IN_GUILD, f"<@{BOT}> hello", (BOT,))],
)
async def test_owner_message_uses_ambient_without_admin(monkeypatch, guild, content, mentions):
    ambient = AsyncMock(return_value="chat reply")
    send = AsyncMock()
    monkeypatch.setattr(bot, "handle_ambient", ambient)
    client = SimpleNamespace(
        settings=SimpleNamespace(owner_id=OWNER, guild_id=_IN_GUILD.id),
        user=SimpleNamespace(id=BOT),
        llm=None,
        store=None,
        sessions=AdminSessions(),
        work=AsyncMock(get=AsyncMock(return_value=None), outstanding=AsyncMock(return_value=[])),
        ambient_limiter=None,
    )
    message = msg(OWNER, content, guild=guild, mentions=mentions)
    message.channel = SimpleNamespace(id=12, send=send)

    await bot.RogerClient.on_message(client, message)

    assert ambient.await_args.kwargs["content"] == "hello"
    assert send.await_args.args == ("chat reply",)


@pytest.mark.parametrize("user_id", [OWNER, OTHER])
async def test_roger_command_is_the_owner_gated_admin_entry(user_id):
    run_admin = AsyncMock(return_value="done")
    record_audit = AsyncMock()
    send = AsyncMock()
    client = SimpleNamespace(
        settings=SimpleNamespace(owner_id=OWNER, guild_id=9),
        sessions=AdminSessions(),
        work=AsyncMock(get=AsyncMock(return_value=None), outstanding=AsyncMock(return_value=[])),
        store=SimpleNamespace(record_audit=record_audit, get_meta=AsyncMock(return_value="a")),
        _run_admin=run_admin,
    )
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        channel_id=12,
        response=SimpleNamespace(send_message=send, defer=AsyncMock()),
        followup=SimpleNamespace(send=send),
    )

    await bot._handle_roger_request(client, interaction, "make a channel")

    if user_id == OWNER:
        assert run_admin.await_args.args[:2] == ("make a channel", OWNER)
        assert send.await_args.args == ("done",)
        assert send.await_args.kwargs["ephemeral"]
        assert interaction.response.defer.await_args.kwargs["ephemeral"]
        record_audit.assert_not_awaited()
    else:
        run_admin.assert_not_awaited()
        assert record_audit.await_args.kwargs["status"] is bot.AuditStatus.GATE_REJECTED
        assert send.await_args.args == (bot.CANNED_DENY,)


def test_request_context_generates_distinct_opaque_ids_and_resets_after_exception():
    with request_context() as first:
        assert len(first) == 16 and int(first, 16) >= 0
    assert current_request_id() is None

    try:
        with request_context() as second:
            raise RuntimeError(second)
    except RuntimeError:
        pass
    assert current_request_id() is None
    assert first != second


def test_json_formatter_includes_bound_request_id_only():
    formatter = _JsonFormatter()
    record = logging.LogRecord("roger.test", logging.INFO, __file__, 1, "hello", (), None)
    assert "request_id" not in json.loads(formatter.format(record))

    with request_context() as request_id:
        assert json.loads(formatter.format(record))["request_id"] == request_id


class _JsonLogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []
        self.setFormatter(_JsonFormatter())

    def emit(self, record):
        self.messages.append(self.format(record))


async def test_ambient_message_failure_logs_bound_request_id_and_resets(monkeypatch):
    async def fail_ambient(**kwargs):
        raise RuntimeError("ambient failed")

    monkeypatch.setattr(bot, "handle_ambient", fail_ambient)
    capture = _JsonLogCapture()
    bot.log.addHandler(capture)
    client = SimpleNamespace(
        settings=SimpleNamespace(owner_id=OWNER, guild_id=_IN_GUILD.id),
        user=SimpleNamespace(id=BOT),
        llm=None,
        store=None,
        sessions=AdminSessions(),
        work=AsyncMock(get=AsyncMock(return_value=None), outstanding=AsyncMock(return_value=[])),
        ambient_limiter=None,
    )
    message = msg(OTHER, "hello", guild=None)
    message.channel = SimpleNamespace(id=12, send=None)
    try:
        with pytest.raises(RuntimeError, match="ambient failed"):
            await bot.RogerClient.on_message(client, message)
    finally:
        bot.log.removeHandler(capture)

    assert current_request_id() is None
    payload = json.loads(capture.messages[-1])
    assert payload["request_id"]
    assert "ambient request failed" in payload["msg"]


async def test_chat_send_failure_logs_bound_request_id_and_resets(monkeypatch):
    async def reply_ambient(**kwargs):
        return "hello"

    async def defer(**kwargs):
        return None

    async def fail_send(*args, **kwargs):
        raise RuntimeError("send failed")

    monkeypatch.setattr(bot, "handle_ambient", reply_ambient)
    capture = _JsonLogCapture()
    bot.log.addHandler(capture)
    client = SimpleNamespace(llm=None, store=None, ambient_limiter=None)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=OTHER),
        channel_id=12,
        response=SimpleNamespace(defer=defer),
        followup=SimpleNamespace(send=fail_send),
    )
    try:
        with pytest.raises(RuntimeError, match="send failed"):
            await bot._handle_chat(client, interaction, "hello")
    finally:
        bot.log.removeHandler(capture)

    assert current_request_id() is None
    payload = json.loads(capture.messages[-1])
    assert payload["request_id"]
    assert "ambient request failed" in payload["msg"]


# --------------------------------------------------------------------------- permission check

# The exact integer deploy/README.md tells the operator to invite with.
DOCUMENTED_INVITE = 268454928


def test_documented_invite_integer_grants_every_required_permission():
    # If this fails, the number in deploy/README.md and the code's requirements have drifted apart.
    assert _missing_permissions(discord.Permissions(DOCUMENTED_INVITE)) == []


def test_no_permissions_flags_all_required_scopes():
    assert set(_missing_permissions(discord.Permissions.none())) == {
        "View Channels",
        "Manage Channels",
        "Manage Roles",
        "Send Messages",
        "Embed Links",
    }


def test_administrator_satisfies_the_check():
    # A member with Administrator resolves to guild_permissions == Permissions.all() at runtime,
    # so nothing is reported missing (we simply never invite Administrator).
    assert _missing_permissions(discord.Permissions.all()) == []


def test_a_single_revoked_scope_is_named():
    perms = discord.Permissions(DOCUMENTED_INVITE)
    perms.update(manage_roles=False)
    assert _missing_permissions(perms) == ["Manage Roles"]


async def test_explicit_handoff_and_exit(monkeypatch):
    client = SimpleNamespace(
        sessions=AdminSessions(),
        work=AsyncMock(get=AsyncMock(return_value=None), outstanding=AsyncMock(return_value=[])),
        settings=SimpleNamespace(owner_id=OWNER, guild_id=9),
        user=SimpleNamespace(id=BOT), _run_admin=AsyncMock(return_value="done"),
        store=SimpleNamespace(recent_admin=AsyncMock(return_value=[])),
    )
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=OTHER, send=AsyncMock()), guild_id=9,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    view = ConversationView(client, "abc")
    assert not await view.interaction_check(interaction)
    interaction.user.id = OWNER
    assert await view.interaction_check(interaction)
    await view.resume.callback(interaction)
    assert client.sessions.current() == "abc"
    message = msg(OWNER, "follow up", guild=None)
    message.channel = SimpleNamespace(send=AsyncMock())
    await bot.RogerClient.on_message(client, message)
    assert client._run_admin.await_args.args[:3] == ("follow up", OWNER, "abc")
    dm = message.channel.send.await_args.kwargs["view"]
    await dm.exit_mode.callback(interaction)
    assert client.sessions.current() is None
    client.sessions.enter("abc")
    client.sessions.deadline = 0
    assert client.sessions.current() is None


async def test_panel_spends_nothing_and_resets_conversation():
    client = SimpleNamespace(
        settings=SimpleNamespace(owner_id=OWNER, guild_id=9), sessions=AdminSessions(),
        work=AsyncMock(get=AsyncMock(return_value=None), outstanding=AsyncMock(return_value=[])),
        store=SimpleNamespace(get_meta=AsyncMock(return_value="a"), set_meta=AsyncMock()),
        get_guild=Mock(return_value=None), _run_admin=AsyncMock(),
        application_flags=discord.ApplicationFlags(),
    )
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=OWNER), channel_id=12, guild_id=9,
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )
    await bot._handle_roger_request(client, interaction, None)
    view = interaction.followup.send.await_args_list[0].kwargs["view"]
    assert view.conversation == "a"
    await view.new.callback(interaction)
    assert client.store.set_meta.await_args.args[1] != "a"
    client._run_admin.assert_not_called()
