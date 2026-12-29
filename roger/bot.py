"""Client, intents, dispatch, owner gate, and the ``/roger`` slash command.

Wires the skeleton and the admin brain: a non-privileged connection, the guild-scoped commands, the
owner gate with audit logging, and message routing. Explicit ``/roger`` requests go to the admin
brain. Owner DMs can continue an explicitly activated admin conversation.
Curated posts run on a configured daily or interval loop.
"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from enum import Enum
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks

from roger import metrics, review
from roger.brains.admin import handle_admin_request, run_validated_tool
from roger.brains.ambient import AmbientLimiter, handle_ambient
from roger.brains.curated import posting_capacity, run_curated_job
from roger.brains.gigabrain import handle_gigabrain_request, run_gigabrain_suggestion
from roger.config import Settings, load_settings
from roger.conversations import (
    AdminSessions,
    ConversationView,
    Reminder,
    channel_conversation,
    deliver_reminders,
    show_tasks,
)
from roger.health import HEARTBEAT_PATH
from roger.llm import LLM
from roger.request_context import current_request_id, request_context
from roger.store import AuditStatus, Store
from roger.tools import executors, moderation, schemas
from roger.tools.context import ToolContext
from roger.tools.guard import GuardError
from roger.work import Checkpoint

log = logging.getLogger("roger")

CANNED_DENY = "Sorry — Roger only takes admin requests from the server owner."
DISCORD_MAX = 2000
CONFIRM_TIMEOUT = 120

# Deployed build identity, baked into the image by the release workflow (Dockerfile ARG →
# ROGER_VERSION). It's image metadata, not host-injected config, so it's read straight from the
# environment rather than through Settings/compose. Defaults to "dev" for local runs.
ROGER_VERSION = os.getenv("ROGER_VERSION", "dev")

# Liveness (§ backlog 1.4): the heartbeat loop refreshes HEARTBEAT_PATH; the Dockerfile HEALTHCHECK
# reads it via `python -m roger.health`. Kept well under health.MAX_AGE_S so a beat can be missed.
HEARTBEAT_INTERVAL_S = 60

# Metrics (§ backlog 3.1): how often the SQLite-sourced gauges are refreshed for Prometheus.
METRICS_REFRESH_S = 30

# Ops watchdog (§ backlog 1.2): a periodic health sweep pushes deduped alerts to the ops channel.
WATCHDOG_INTERVAL_MIN = 10
BUDGET_ALERT_FRACTION = 0.8  # warn once a brain crosses this share of its daily token cap
_DAY_S = 24 * 3600  # budget/job alerts: at most one per day (naturally re-armed by the date key)
_PERM_ALERT_COOLDOWN_S = 6 * 3600  # a missing scope re-reminds every 6h while it stays broken


# --------------------------------------------------------------------------- logging


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        if request_id := current_request_id():
            payload["request_id"] = request_id
        return json.dumps(payload, default=str)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    # discord.py is noisy at INFO; keep the gateway chatter at WARNING.
    logging.getLogger("discord").setLevel(logging.WARNING)


def _chunk(text: str, limit: int = DISCORD_MAX) -> list[str]:
    """Split ``text`` into <= ``limit``-char pieces, preferring a line break over a hard cut."""
    if len(text) <= limit:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:  # no newline to break on within the limit — hard cut
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


async def _send_chunked(send: Callable[..., Awaitable[Any]], text: str) -> None:
    """Send ``text`` as one message, or several in succession if it exceeds Discord's cap."""
    for chunk in _chunk(text):
        await send(chunk, allowed_mentions=discord.AllowedMentions.none())


async def _send_report(send: Callable[..., Awaitable[Any]], text: str) -> None:
    """Send short text inline; send long text as one message with a markdown file attached.

    Gigabrain's longer answers read better as one attached report than as several chunked
    message bubbles — attachments cap far above 2000 chars, so this never truncates either.
    """
    if len(text) <= DISCORD_MAX:
        await send(text, allowed_mentions=discord.AllowedMentions.none())
        return
    file = discord.File(io.BytesIO(text.encode("utf-8")), filename="gigabrain-report.md")
    await send(
        "That ran long — full analysis attached.",
        file=file,
        allowed_mentions=discord.AllowedMentions.none(),
    )


_MENTION_RE = re.compile(r"<@!?\d+>")


def _strip_mentions(content: str) -> str:
    return _MENTION_RE.sub("", content).strip()


# --------------------------------------------------------------------------- confirm flow


class _ConfirmView(discord.ui.View):
    """Owner-only ✅/❌ buttons for a pending change. Timeout counts as a deny."""

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self._owner_id = owner_id
        self.value: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._owner_id:
            await interaction.response.send_message("Not your call.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, emoji="✅")
    async def approve(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.value is not None or self.is_finished():
            return
        self.value = False
        await interaction.response.edit_message(content="Approved.", view=None)
        self.value = True
        self.stop()

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌")
    async def deny(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.value is not None or self.is_finished():
            return
        self.value = False
        await interaction.response.edit_message(content="Denied.", view=None)
        self.stop()


def _make_confirmer(
    send: Callable[..., Awaitable[Any]], owner_id: int
) -> Callable[[str], Awaitable[bool]]:
    async def confirm(diff: str) -> bool:
        view = _ConfirmView(owner_id)
        await send(
            content=f"**Confirm this change:**\n```\n{diff}\n```",
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        expired = await view.wait()
        return not expired and bool(view.value)

    return confirm


# --------------------------------------------------------------------------- dispatch


class Route(Enum):
    IGNORE = "ignore"
    AMBIENT_DM = "ambient_dm"
    AMBIENT_MENTION = "ambient_mention"


def classify_message(
    message: discord.Message, *, bot_user_id: int, guild_id: int
) -> Route:
    """Pure routing decision — no side effects, so it is unit-testable with fakes.

    Because the privileged ``message_content`` intent is OFF, guild messages that neither mention
    Roger nor arrive in a DM show up with empty content and are ignored by design.
    """
    if message.author.id == bot_user_id:
        return Route.IGNORE
    if not (message.content or "").strip():
        return Route.IGNORE
    if message.guild is None:  # DM
        return Route.AMBIENT_DM
    if message.guild.id != guild_id:
        return Route.IGNORE
    if any(user.id == bot_user_id for user in message.mentions):
        return Route.AMBIENT_MENTION
    return Route.IGNORE


# --------------------------------------------------------------------------- permissions

# The gateway permissions Roger's tools actually need — matches the invite set in deploy/README.md.
REQUIRED_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("view_channel", "View Channels"),
    ("manage_channels", "Manage Channels"),
    ("manage_roles", "Manage Roles"),
    ("send_messages", "Send Messages"),
    ("embed_links", "Embed Links"),
)


def _missing_permissions(perms: discord.Permissions) -> list[str]:
    """Names of the required permissions Roger is *not* granted (pure, so it unit-tests cleanly)."""
    return [label for attr, label in REQUIRED_PERMISSIONS if not getattr(perms, attr)]


# Every optional channel a brain posts to unprompted — each is worth confirming Roger can actually
# reach *before* the feature that needs it silently fails days or weeks later on a scheduled tick.
_CONFIGURED_CHANNELS: tuple[tuple[str, str], ...] = (
    ("ops_channel_id", "ops"),
    ("gigabrain_channel_id", "gigabrain check-in"),
    ("curated_channel_id", "curated"),
)

_CURATED_CHANNEL_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
    ("embed_links", "Embed Links"),
)

_POSTABLE_CHANNEL_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
)


def _unreachable_channels(guild: Any, settings: Settings) -> list[str]:
    """Configured channel IDs Roger can't actually see or post in (pure given a live guild+config).

    A guild-level permission grant (``_missing_permissions``) says nothing about a *specific*
    channel — a per-channel overwrite can still deny Roger there. This is the check that would
    have caught a wrong or unpermissioned ``GIGABRAIN_CHANNEL_ID`` at boot instead of on the first
    silent scheduled-tick failure.
    """
    problems = []
    for attr, label in _CONFIGURED_CHANNELS:
        channel_id = getattr(settings, attr, None)
        if channel_id is None:
            continue
        channel = guild.get_channel(channel_id)
        if channel is None:
            problems.append(f"{label} channel {channel_id} not found")
            continue
        if not callable(getattr(channel, "send", None)):
            problems.append(f"{label} channel #{channel.name} is not postable")
            continue
        required = (
            _CURATED_CHANNEL_PERMISSIONS if attr == "curated_channel_id"
            else _POSTABLE_CHANNEL_PERMISSIONS
        )
        permissions = channel.permissions_for(guild.me)
        missing = [name for perm, name in required if not getattr(permissions, perm)]
        if missing:
            problems.append(
                f"{label} channel #{channel.name} not postable (missing {', '.join(missing)})"
            )
    return problems


# --------------------------------------------------------------------------- status & ops

_BRAINS = ("admin", "ambient", "curated", "gigabrain")


def _daily_caps(settings: Settings) -> dict[str, int]:
    """Per-brain daily token caps, keyed by brain (shared by /status and the watchdog)."""
    return {
        "admin": settings.daily_tokens_admin,
        "ambient": settings.daily_tokens_ambient,
        "curated": settings.daily_tokens_curated,
        "gigabrain": settings.daily_tokens_gigabrain,
    }


def _daily_usd_caps(settings: Settings) -> dict[str, float]:
    """Per-brain daily USD caps, keyed by brain (0 = disabled). Mirrors `_daily_caps`."""
    return {
        "admin": settings.daily_usd_admin,
        "ambient": settings.daily_usd_ambient,
        "curated": settings.daily_usd_curated,
        "gigabrain": settings.daily_usd_gigabrain,
    }


def _boot_header(
    version: str, missing: list[str], channel_problems: list[str], openrouter_problems: list[str]
) -> str:
    """Header of the boot self-report (pure): health glyph + the deployed build.

    The full state block — permissions, token/dollar spend, curated schedule, recent actions — is
    rendered separately by ``gather_status`` and appended under this header, so the ops channel gets
    a complete snapshot on every deploy instead of a bare "online" line. A missing required scope
    adds an actionable re-invite hint here (it's the one thing you must fix by hand off-box); an
    unreachable configured channel, or a bad OpenRouter key/model ID, gets its own line for the same
    reason — all three are things you'd otherwise only discover when a feature silently fails later.
    """
    lines = []
    if missing:
        lines.append(
            f"Missing permissions: **{', '.join(missing)}** — admin tools that need them will "
            "fail; re-invite per `deploy/README.md`."
        )
    if channel_problems:
        lines.append("Channel config: " + "; ".join(channel_problems))
    if openrouter_problems:
        lines.append("OpenRouter config: " + "; ".join(openrouter_problems))
    if lines:
        return f"⚠️ **roger online** · `{version}`\n" + "\n".join(lines)
    return f"✅ **roger online** · `{version}`"


def _hhmm(ts: float, tz: str) -> str:
    return datetime.datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%H:%M")


def _format_status(
    *,
    guild_name: str,
    missing_perms: list[str],
    channel_problems: list[str],
    usage: dict[str, int],
    caps: dict[str, int],
    cost: dict[str, float],
    recent_audit: list[dict[str, Any]],
    tz: str,
    usd_caps: dict[str, float] | None = None,
    curated_hour: int = 7,
    curated_configured: bool = False,
    curated_check_interval_minutes: int = 0,
    curated_max_posts_per_day: int = 1,
    curated_min_spacing_minutes: int = 60,
    curated_max_observations_per_day: int = 8,
    curated_state: dict[str, Any] | None = None,
    curated_last_check: dict[str, Any] | None = None,
    curated_last_decision: dict[str, Any] | None = None,
    curated_last_input: dict[str, Any] | None = None,
    curated_budget: dict[str, Any] | None = None,
    curated_attempt_cap: int = 0,
    curated_workflow_cap: int = 0,
    curated_profile_last_call: dict[str, Any] | None = None,
) -> str:
    """Render the /status readout body (pure). The caller wraps it in a code block."""
    usd_caps = usd_caps or {}
    perms = "OK" if not missing_perms else "MISSING: " + ", ".join(missing_perms)
    channels = "OK" if not channel_problems else "; ".join(channel_problems)
    lines = [
        f"roger status — {guild_name}",
        f"permissions: {perms}",
        f"channels: {channels}",
        "spend today (tokens used / cap · cost / $ cap if set):",
    ]
    total_cost = 0.0
    for brain in _BRAINS:
        spent = cost.get(brain, 0.0)
        total_cost += spent
        cost_str = f"${spent:.4f}"
        usd_cap = usd_caps.get(brain, 0.0)
        if usd_cap > 0:
            cost_str += f" / ${usd_cap:.4f}"
        lines.append(
            f"  {brain:<10}{usage.get(brain, 0):>8,} / {caps.get(brain, 0):<8,}  {cost_str}"
        )
    lines.append(f"  {'total':<29}  ${total_cost:.4f}")
    curated = f"{curated_hour:02d}:00 {tz}" if curated_configured else "unconfigured"
    if curated_configured and curated_check_interval_minutes:
        curated = f"checks every {curated_check_interval_minutes} min ({tz} daily limits)"
    lines.append(f"curated: {curated}")
    if curated_budget is not None:
        lines.append("curated model budget (host day; unresolved calls carry forward):")
        for category in ("used", "reserved", "unknown"):
            lines.append(
                f"  {category}: {curated_budget[f'{category}_tokens']:,} tokens; "
                f"${curated_budget[f'{category}_usd']:.6f}"
            )
        lines.append(
            f"curated model attempts: {curated_budget['attempts_today']}/{curated_attempt_cap}; "
            f"workflows: {curated_budget['workflows_today']}/{curated_workflow_cap}"
        )
        if curated_budget["overrun_attempts"]:
            lines.append("curated reservation hold: reservation_overrun; reconciliation required")
        if curated_profile_last_call:
            lines.append(f"curated last model result: {curated_profile_last_call['status']}")
    if curated_configured and curated_state is not None:
        lines.append(
            f"curated allowance: {curated_state['remaining_posts']}/{curated_max_posts_per_day} "
            f"posts; {curated_state['remaining_observations']}/"
            f"{curated_max_observations_per_day} observations"
        )
        lines.append(
            f"curated spacing: {curated_min_spacing_minutes} min; "
            f"{curated_state['spacing_remaining_seconds']}s remaining; "
            f"pending deliveries: {curated_state['pending_deliveries']}"
        )
    if curated_last_check:
        lines.append(f"curated last check: {curated_last_check['status']}")
    if curated_last_decision and (
        not curated_last_check or curated_last_decision["status"] != curated_last_check["status"]
    ):
        lines.append(f"curated last decision: {curated_last_decision['status']}")
    if curated_last_input:
        age = curated_last_input["source_age_hours"]
        if age is not None:
            checked_at = datetime.datetime.fromisoformat(curated_last_input["checked_at"])
            age += (datetime.datetime.now(datetime.UTC) - checked_at).total_seconds() / 3600
        age_text = f"{age:.1f}h old" if age is not None else "age unknown"
        lines.append(f"curated last input: {curated_last_input['run_id'] or 'none'} ({age_text})")
    if recent_audit:
        lines.append("recent actions:")
        for row in recent_audit:
            when = _hhmm(row["ts"], tz)
            tool = row.get("tool") or "—"
            detail = f" ({row['detail']})" if row.get("detail") else ""
            # 16-wide: the longest tool name (`set_permissions`) is 15, so a gap is always left.
            lines.append(f"  {when}  {tool:<16}{row.get('status', '?')}{detail}")
    return "\n".join(lines)


async def gather_status(*, store: Store, settings: Settings, guild: Any) -> str:
    """Gather live status and render the /status body. Kept client-free so it unit-tests alone."""
    guild_name = guild.name if guild is not None else str(settings.guild_id)
    have_guild = guild is not None and guild.me is not None
    missing = _missing_permissions(guild.me.guild_permissions) if have_guild else []
    channel_problems = _unreachable_channels(guild, settings) if have_guild else []
    usage = {brain: await store.usage_today(brain) for brain in _BRAINS}
    cost = {brain: await store.cost_today(brain) for brain in _BRAINS}
    caps = _daily_caps(settings)
    usd_caps = _daily_usd_caps(settings)
    now = datetime.datetime.now(datetime.UTC)
    local_date = now.astimezone(ZoneInfo(settings.tz)).date().isoformat()
    state = posting_capacity(await store.curated_delivery_state(local_date),
                             settings, now.timestamp())
    check = await store.curated_check_state()
    observations = check["observations"] if check["local_date"] == local_date else 0
    state["remaining_observations"] = max(0, settings.curated_max_observations_per_day
                                          - observations)
    return _format_status(
        guild_name=guild_name,
        missing_perms=missing,
        channel_problems=channel_problems,
        usage=usage,
        caps=caps,
        cost=cost,
        usd_caps=usd_caps,
        recent_audit=await store.fetch_audit(limit=8),
        curated_hour=settings.curated_hour,
        curated_configured=settings.curated_channel_id is not None,
        curated_check_interval_minutes=settings.curated_check_interval_minutes,
        curated_max_posts_per_day=settings.curated_max_posts_per_day,
        curated_min_spacing_minutes=settings.curated_min_spacing_minutes,
        curated_max_observations_per_day=settings.curated_max_observations_per_day,
        curated_state=state,
        curated_last_check=json.loads(await store.get_meta("curated_last_check") or "{}"),
        curated_last_decision=json.loads(await store.get_meta("curated_last_decision") or "{}"),
        curated_last_input=json.loads(await store.get_meta("curated_last_input") or "{}"),
        curated_budget=(await store.curated_budget_state()
                        if getattr(settings, "curated_request_profile", "legacy") != "legacy"
                        else None),
        curated_attempt_cap=getattr(settings, "daily_attempts_curated", 0),
        curated_workflow_cap=getattr(settings, "daily_workflows_curated", 0),
        curated_profile_last_call=json.loads(
            await store.get_meta("curated_profile_last_call") or "{}",
        ),
        tz=settings.tz,
    )


# --------------------------------------------------------------------------- ops alerting


class OpsNotifier:
    """Dedupes ops-channel alerts so a persistent condition pings once per cooldown, not every tick.

    State is in-memory only. A restart re-arms every key, which is fine: startup re-evaluates live
    state and the boot self-report already re-announces health, so nothing is silently lost.
    """

    def __init__(
        self,
        send: Callable[[str], Awaitable[Any]],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send = send
        self._clock = clock
        self._last: dict[str, float] = {}

    async def alert(self, key: str, message: str, *, cooldown_s: float) -> bool:
        """Post the message unless this key already fired within its cooldown window."""
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < cooldown_s:
            return False
        # Mark before send; _post_ops swallows its own failures and never raises.
        self._last[key] = now
        await self._send(message)
        return True


def _budget_alert(
    brain: str,
    used: int,
    cap: int,
    cost: float,
    *,
    usd_cap: float = 0.0,
    fraction: float = BUDGET_ALERT_FRACTION,
) -> str | None:
    """Alert text once ``brain`` crosses ``fraction`` of its daily token or $ cap, else None (pure).

    The two caps are independent — whichever fraction is worse decides both whether this fires
    and the wording (exhausted vs. approaching). A disabled cap (``cap`` or ``usd_cap`` <= 0)
    contributes 0 to that comparison, so it can never itself trigger an alert.
    """
    token_frac = used / cap if cap > 0 else 0.0
    usd_frac = cost / usd_cap if usd_cap > 0 else 0.0
    worst = max(token_frac, usd_frac)
    if worst < fraction:
        return None
    detail = f"{used:,} / {cap:,} tokens today" if cap > 0 else f"{used:,} tokens today"
    if usd_cap > 0:
        detail += f" · ${cost:.4f} / ${usd_cap:.4f}"
    else:
        detail += f" (${cost:.4f})"
    if worst >= 1.0:
        return f"⚠️ **{brain} budget exhausted** — {detail}. Calls refused until the daily reset."
    pct = round(100 * worst)
    return f"⚠️ **{brain} budget {pct}%** — {detail}. Approaching the daily cap."


def _curated_problem(status: str) -> str | None:
    if status in {
        "posted", "already posted", "no post-worthy items", "unchanged input; skipped",
        "spacing deferred", "daily posting limit reached", "observation already in progress",
        "daily observation limit reached", "observation expired; skipped",
    }:
        return None
    return status


# Gigabrain statuses that mean "nothing to flag" — including its own self-gating no-ops.
_GIGABRAIN_OK_PREFIXES = ("delivered", "not due yet", "periodic suggestions not configured")


def _gigabrain_problem(status: str) -> str | None:
    """The gigabrain suggestion status if it signals a problem worth alerting on, else None."""
    if any(status.startswith(prefix) for prefix in _GIGABRAIN_OK_PREFIXES):
        return None
    return status


def _touch_heartbeat(path: str = HEARTBEAT_PATH) -> None:
    """Rewrite the liveness file so its mtime is now (content is informational only)."""
    with open(path, "w") as handle:
        handle.write(str(time.time()))


# --------------------------------------------------------------------------- client


class RogerClient(discord.Client):
    def __init__(self, settings: Settings, store: Store, llm: LLM) -> None:
        # Intents.default() has message_content, members, and presences OFF — invariant §2.1.
        super().__init__(intents=discord.Intents.default())
        self.settings = settings
        self.store = store
        self.llm = llm
        self.tree = app_commands.CommandTree(self)
        self._guild = discord.Object(id=settings.guild_id)
        self.sessions = AdminSessions()
        self.work = store.work(settings.owner_id, settings.guild_id)
        self.ambient_limiter = AmbientLimiter(
            settings.ambient_rate_per_user,
            settings.ambient_rate_window_s,
            settings.ambient_global_hourly,
        )
        self._perms_checked = False
        self._ops = OpsNotifier(self._post_ops)
        self._last_prune_date: str | None = None
        self._metrics_server: Any = None

    async def setup_hook(self) -> None:
        self._assert_non_privileged()
        _register_commands(self)
        # Guild-scoped sync is instant and never leaks the command to other servers.
        await self.tree.sync(guild=self._guild)
        await self._maybe_prune()  # tidy expired rows on boot; the watchdog repeats it daily
        for row in await self.work.outstanding():
            if row["delivery"] in ("sent", "unconfirmed"):
                self.add_view(Reminder(self, row["conversation"]))
        self._reminders.start()
        self._heartbeat.start()  # liveness for the Dockerfile HEALTHCHECK (always on)
        if self.settings.metrics_port:
            self._metrics_server = metrics.start_server(self.settings.metrics_port)
            await metrics.refresh(self.store, self.settings, ROGER_VERSION)
            self._metrics_refresh.start()
        # The public news loop stays off until a channel is configured.
        if self.settings.curated_channel_id is not None:
            if self.settings.curated_check_interval_minutes:
                self._curated_loop.change_interval(
                    minutes=self.settings.curated_check_interval_minutes
                )
                log.info("curated input checked every %d minutes",
                         self.settings.curated_check_interval_minutes)
            else:
                self._curated_loop.change_interval(
                    time=datetime.time(
                        hour=self.settings.curated_hour, tzinfo=ZoneInfo(self.settings.tz)
                    )
                )
                log.info("curated input checked daily at %02d:00 %s",
                         self.settings.curated_hour, self.settings.tz)
            self._curated_loop.start()
        # Giga Brain checks its configured interval on each daily tick (§12).
        if self.settings.gigabrain_interval_days > 0:
            self._gigabrain_loop.change_interval(
                time=datetime.time(
                    hour=self.settings.gigabrain_hour, tzinfo=ZoneInfo(self.settings.tz)
                )
            )
            self._gigabrain_loop.start()
            log.info(
                "gigabrain suggestions checked daily at %02d:00 %s (every %d day(s))",
                self.settings.gigabrain_hour,
                self.settings.tz,
                self.settings.gigabrain_interval_days,
            )
        # The watchdog only earns its keep when there's an ops channel to post alerts to.
        if self.settings.ops_channel_id is not None:
            self._watchdog.start()
            log.info("ops watchdog started (every %d min)", WATCHDOG_INTERVAL_MIN)

    def _assert_non_privileged(self) -> None:
        i = self.intents
        if i.message_content or i.members or i.presences:
            raise RuntimeError(
                "privileged intents must stay off "
                f"(message_content={i.message_content}, members={i.members}, "
                f"presences={i.presences})"
            )

    async def on_ready(self) -> None:
        log.info("roger online as %s (guild=%s)", self.user, self.settings.guild_id)
        await self._restore_presence()  # reconnects clear presence — reapply the saved outfit
        await self._startup_report()

    async def _restore_presence(self) -> None:
        """Reapply the persisted presence outfit. Runs each on_ready — reconnects reset it."""
        raw = await self.store.get_meta(executors.PRESENCE_META_KEY)
        if not raw:
            return
        try:
            await executors.apply_presence(self, json.loads(raw))
        except (json.JSONDecodeError, discord.DiscordException):
            log.exception("failed to restore persisted presence")

    async def _startup_report(self) -> None:
        # on_ready fires again on every reconnect; report once per process.
        if self._perms_checked:
            return
        guild = self.get_guild(self.settings.guild_id)
        if guild is None or guild.me is None:
            log.warning("can't verify permissions — guild %s not visible", self.settings.guild_id)
            return
        self._perms_checked = True
        missing = _missing_permissions(guild.me.guild_permissions)
        if missing:
            log.warning(
                "missing Discord permissions: %s — admin tools that need them will 403; re-invite "
                "with the set in deploy/README.md (never Administrator)",
                ", ".join(missing),
            )
        else:
            log.info("permission check ok — all required scopes granted")
        channel_problems = _unreachable_channels(guild, self.settings)
        if channel_problems:
            log.warning("configured channel problems: %s", "; ".join(channel_problems))
        openrouter_problems = await self.llm.preflight()
        if openrouter_problems:
            log.warning("OpenRouter config problems: %s", "; ".join(openrouter_problems))
        header = _boot_header(ROGER_VERSION[:12], missing, channel_problems, openrouter_problems)
        body = await gather_status(store=self.store, settings=self.settings, guild=guild)
        await self._post_ops(f"{header}\n```\n{body}\n```")

    async def _post_ops(self, message: str) -> None:
        """Best-effort post to the ops channel; never let a failure here take down startup."""
        channel_id = self.settings.ops_channel_id
        if channel_id is None:
            return
        channel = self.get_channel(channel_id)
        if channel is None:
            log.warning("ops channel %s not found — skipping self-report", channel_id)
            return
        try:
            await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
        except discord.DiscordException:
            log.exception("failed to post to ops channel %s", channel_id)

    async def on_message(self, message: discord.Message) -> None:
        route = classify_message(
            message,
            bot_user_id=self.user.id,
            guild_id=self.settings.guild_id,
        )
        if route is Route.AMBIENT_DM and message.author.id == self.settings.owner_id:
            conversation = self.sessions.current()
            if conversation:
                with request_context():
                    async with self.sessions.lock:
                        if conversation != self.sessions.current():
                            await message.channel.send("Admin session changed. Please resend.")
                            return
                        self.sessions.enter(conversation)
                        await _admin_reply(
                            self, message.content, conversation, message.channel.send, dm=True,
                        )
                return
        if route in (Route.AMBIENT_DM, Route.AMBIENT_MENTION):
            with request_context():
                try:
                    content = message.content
                    if route is Route.AMBIENT_MENTION:
                        content = _strip_mentions(content)  # §5: strip the mention first
                        if not content:
                            return
                    reply = await handle_ambient(
                        content=content,
                        user_id=message.author.id,
                        channel_id=message.channel.id,
                        llm=self.llm,
                        store=self.store,
                        limiter=self.ambient_limiter,
                    )
                    if reply:
                        await _send_chunked(message.channel.send, reply)
                except Exception:
                    log.exception("ambient request failed for user %s", message.author.id)
                    raise

    @tasks.loop(seconds=60)
    async def _reminders(self) -> None:
        try:
            await deliver_reminders(self)
            await self._maybe_prune()
        except Exception:
            log.warning("Reminder check failed. Delivery status is in /roger.")

    @_reminders.before_loop
    async def _before_reminders(self) -> None:
        await self.wait_until_ready()

    async def moderate(
        self, interaction: discord.Interaction, args: schemas.RemoveTimeoutArgs,
    ) -> None:
        send = partial(interaction.followup.send, ephemeral=True)
        if (interaction.user.id != self.settings.owner_id
                or interaction.guild_id != self.settings.guild_id):
            await send(CANNED_DENY)
            return
        guild = self.get_guild(self.settings.guild_id)
        if not guild:
            await send("Server unavailable.")
            return
        name = "timeout_member" if isinstance(args, schemas.TimeoutMemberArgs) else "remove_timeout"
        with request_context():
            async with self.sessions.lock:
                result, status, detail = await run_validated_tool(
                    schemas.REGISTRY[name], args, guild,
                    _make_confirmer(send, self.settings.owner_id),
                    ToolContext(client=self, settings=self.settings),
                )
                await self.store.record_audit(
                    actor_id=interaction.user.id, brain="admin", tool=name,
                    args=args.model_dump(), status=status, detail=detail,
                )
                if status != AuditStatus.OK:
                    error = result.get("error") if status == AuditStatus.INVALID else None
                    await send(error or ("Declined or expired." if status == AuditStatus.DENIED
                                         else "Outcome uncertain. Check Discord before retrying."))
                    return
                key = uuid.uuid4().hex
                expiry = result["timeout_until"]
                action = f"Timed out until {expiry}" if expiry else "Timeout lifted"
                await self.work.ensure(key, f"Review moderation of member {args.member}")
                await self.work.update(key, notes=args.evidence or "", progress=action)
                await send(f"{action} · member {args.member}. Set a follow-up?",
                           view=ConversationView(self, key))

    async def _run_admin(
        self,
        request: str,
        actor_id: int,
        conversation_id: str,
        send: Callable[..., Awaitable[Any]],
    ) -> str:
        guild = self.get_guild(self.settings.guild_id)
        if guild is None:
            return "I can't see the configured guild right now."
        confirm = _make_confirmer(send, self.settings.owner_id)
        ctx = ToolContext(llm=self.llm, store=self.store, settings=self.settings, client=self)
        ctx.checkpoint = Checkpoint(self.work, conversation_id)
        ctx.show_tasks = partial(show_tasks, self, send)
        try:
            return await handle_admin_request(
                request=request,
                guild=guild,
                actor_id=actor_id,
                llm=self.llm,
                store=self.store,
                confirm=confirm,
                ctx=ctx,
                conversation_id=conversation_id,
                notify_ops=self._post_ops,
            )
        except Exception:
            # Never leave a deferred interaction hanging — reply, then surface it in the logs.
            log.exception("admin request failed for actor %s", actor_id)
            return "Something went wrong handling that — check the logs."

    async def _run_gigabrain(self, request: str, actor_id: int, channel_id: int) -> str:
        guild = self.get_guild(self.settings.guild_id)
        if guild is None:
            return "I can't see the configured guild right now."
        ctx = ToolContext(llm=self.llm, store=self.store, settings=self.settings, client=self)
        try:
            return await handle_gigabrain_request(
                request=request,
                guild=guild,
                actor_id=actor_id,
                llm=self.llm,
                store=self.store,
                ctx=ctx,
                channel_id=channel_id,
            )
        except Exception:
            log.exception("gigabrain request failed for actor %s", actor_id)
            return "Something went wrong handling that — check the logs."

    @tasks.loop(time=datetime.time(hour=7))
    async def _curated_loop(self) -> None:
        await self._run_scheduled_curated()

    async def _run_scheduled_curated(self) -> None:
        try:
            result = await run_curated_job(
                client=self, settings=self.settings, llm=self.llm, store=self.store
            )
            status = str(result.get("status", ""))
            log.info("scheduled curated outcome: %s",
                     {key: value for key, value in result.items() if key != "title"})
        except Exception:
            log.exception("scheduled curated post failed unexpectedly")
            status = "unexpected error"
        log.info("scheduled curated post: %s", status)
        problem = _curated_problem(status)
        if problem:
            await self._ops.alert(
                f"curated:{time.strftime('%Y-%m-%d')}",
                f"⚠️ **curated post problem** — {problem}",
                cooldown_s=_DAY_S,
            )

    @_curated_loop.before_loop
    async def _before_curated(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(time=datetime.time(hour=9))
    async def _gigabrain_loop(self) -> None:
        result = await run_gigabrain_suggestion(
            client=self, settings=self.settings, llm=self.llm, store=self.store
        )
        status = str(result.get("status", ""))
        log.info("gigabrain periodic check: %s", status)
        problem = _gigabrain_problem(status)
        if problem:
            await self._ops.alert(
                f"gigabrain:{time.strftime('%Y-%m-%d')}",
                f"⚠️ **gigabrain problem** — {problem}",
                cooldown_s=_DAY_S,
            )

    @_gigabrain_loop.before_loop
    async def _before_gigabrain(self) -> None:
        await self.wait_until_ready()

    async def _maybe_prune(self) -> None:
        """Prune expired rows at most once per calendar day (called at boot and by the watchdog)."""
        today = time.strftime("%Y-%m-%d")
        if today == self._last_prune_date:
            return
        self._last_prune_date = today
        log.info("pruned expired rows: %s", await self.store.prune())

    @tasks.loop(minutes=WATCHDOG_INTERVAL_MIN)
    async def _watchdog(self) -> None:
        """Periodic health sweep → deduped ops alerts: permission loss and budget thresholds."""
        await self._maybe_prune()
        guild = self.get_guild(self.settings.guild_id)
        if guild is not None and guild.me is not None:
            missing = _missing_permissions(guild.me.guild_permissions)
            if missing:
                await self._ops.alert(
                    f"perms:{','.join(sorted(missing))}",
                    f"⚠️ **permission loss** — missing **{', '.join(missing)}**; "
                    "re-invite per `deploy/README.md`.",
                    cooldown_s=_PERM_ALERT_COOLDOWN_S,
                )
            channel_problems = _unreachable_channels(guild, self.settings)
            if channel_problems:
                await self._ops.alert(
                    f"channels:{','.join(sorted(channel_problems))}",
                    f"⚠️ **channel config problem** — {'; '.join(channel_problems)}",
                    cooldown_s=_PERM_ALERT_COOLDOWN_S,
                )
        caps = _daily_caps(self.settings)
        usd_caps = _daily_usd_caps(self.settings)
        today = time.strftime("%Y-%m-%d")
        for brain in _BRAINS:
            message = _budget_alert(
                brain,
                await self.store.usage_today(brain),
                caps[brain],
                await self.store.cost_today(brain),
                usd_cap=usd_caps[brain],
            )
            if message:
                await self._ops.alert(f"budget:{brain}:{today}", message, cooldown_s=_DAY_S)

    @_watchdog.before_loop
    async def _before_watchdog(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=HEARTBEAT_INTERVAL_S)
    async def _heartbeat(self) -> None:
        # A tick proves the event loop is turning; a wedge stops it and the file goes stale.
        _touch_heartbeat()

    @_heartbeat.before_loop
    async def _before_heartbeat(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=METRICS_REFRESH_S)
    async def _metrics_refresh(self) -> None:
        await metrics.refresh(self.store, self.settings, ROGER_VERSION)

    @_metrics_refresh.before_loop
    async def _before_metrics_refresh(self) -> None:
        await self.wait_until_ready()

    async def close(self) -> None:
        self._reminders.cancel()
        # Stop the metrics WSGI thread before the loop tears down; then hand off to discord.py.
        if self._metrics_server is not None:
            self._metrics_server.shutdown()
            self._metrics_server = None
        await super().close()


def _register_commands(client: RogerClient) -> None:
    @client.tree.command(
        name="roger",
        description="Ask Roger to manage the server (owner only).",
        guild=client._guild,
    )
    @app_commands.describe(request="What you want Roger to do, in plain language.")
    async def roger_cmd(interaction: discord.Interaction, request: str | None = None) -> None:
        await _handle_roger_request(client, interaction, request)

    @client.tree.command(
        name="review", description="Browse history privately (owner only).", guild=client._guild,
    )
    @app_commands.describe(
        channel="Text channel or thread (default: here)", member="Only this author",
        start="First day, YYYY-MM-DD in server time", end="Exclusive end day, YYYY-MM-DD",
        keyword="Text to match, ignoring case",
    )
    async def review_cmd(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.Thread | None = None,
        member: discord.User | None = None, start: str | None = None, end: str | None = None,
        keyword: str | None = None,
    ) -> None:
        try:
            query = review.Query(
                channel.id if channel else interaction.channel_id, member.id if member else None,
                keyword, review.day(start, client.settings.tz), review.day(end, client.settings.tz),
            )
        except GuardError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await review.browse(client, interaction, query)

    @client.tree.command(
        name="chat",
        description="Chat with Roger's ambient persona.",
        guild=client._guild,
    )
    @app_commands.describe(message="Something to say to Roger.")
    async def chat_cmd(interaction: discord.Interaction, message: str) -> None:
        await _handle_chat(client, interaction, message)

    @client.tree.command(
        name="status",
        description="Roger's operational status: permissions, token spend, recent actions (owner).",
        guild=client._guild,
    )
    async def status_cmd(interaction: discord.Interaction) -> None:
        await _handle_status(client, interaction)

    @client.tree.command(
        name="gigabrain",
        description="Ask Roger to think hard about the server — read-only, owner only.",
        guild=client._guild,
    )
    @app_commands.describe(request="What you want Roger to think about or analyze.")
    async def gigabrain_cmd(interaction: discord.Interaction, request: str) -> None:
        await _handle_gigabrain_request(client, interaction, request)


async def _handle_roger_request(
    client: RogerClient, interaction: discord.Interaction, request: str | None
) -> None:
    with request_context():
        user_id = interaction.user.id

        # Owner gate (§2.3): runs before any LLM dispatch — zero tokens spent on a non-owner.
        if user_id != client.settings.owner_id:
            await client.store.record_audit(
                actor_id=user_id,
                brain="admin",
                tool=None,
                args={"request": request},
                status=AuditStatus.GATE_REJECTED,
                detail="non-owner /roger",
            )
            await interaction.response.send_message(CANNED_DENY, ephemeral=True)
            log.info("gate rejected /roger from non-owner %s", user_id)
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        async with client.sessions.lock:
            conversation = await channel_conversation(client, interaction.channel_id)
            send = partial(interaction.followup.send, ephemeral=True)
            row = await client.work.get(conversation)
            if row and row["state"] in ("complete", "cancelled"):
                conversation = await channel_conversation(client, interaction.channel_id, new=True)
            if not request:
                guild = client.get_guild(client.settings.guild_id)
                missing = _missing_permissions(guild.me.guild_permissions) if guild else ["server"]
                await send(
                    "**Roger · Admin**\nAsk /roger about channels, roles, permissions or posts.\n"
                    f"Missing permissions: {', '.join(missing) or 'none'}\n"
                    f"{review.access_status(client)} · /review for filters\n"
                    f"{moderation.status(guild)}",
                    view=ConversationView(client, conversation),
                )
                await show_tasks(client, send, await client.work.outstanding())
                return
            await _admin_reply(client, request, conversation, send)


async def _admin_reply(
    client: RogerClient, request: str, conversation: str, send: Callable[..., Awaitable[Any]],
    *, dm: bool = False,
) -> None:
    reply = await client._run_admin(request, client.settings.owner_id, conversation, send)
    chunks = _chunk(("**Admin** · " if dm else "") + reply)
    for index, chunk in enumerate(chunks):
        kwargs = {}
        if index == len(chunks) - 1:
            kwargs["view"] = ConversationView(client, conversation, dm=dm)
        await send(chunk, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def _handle_gigabrain_request(
    client: RogerClient, interaction: discord.Interaction, request: str
) -> None:
    user_id = interaction.user.id

    # Owner gate (§2.3): runs before any LLM dispatch — zero tokens spent on a non-owner.
    if user_id != client.settings.owner_id:
        await client.store.record_audit(
            actor_id=user_id,
            brain="gigabrain",
            tool=None,
            args={"request": request},
            status=AuditStatus.GATE_REJECTED,
            detail="non-owner /gigabrain",
        )
        await interaction.response.send_message(CANNED_DENY, ephemeral=True)
        log.info("gate rejected /gigabrain from non-owner %s", user_id)
        return

    # Owner path. defer() up front — model + tool round-trips exceed Discord's 3s ack window.
    await interaction.response.defer(thinking=True)
    reply = await client._run_gigabrain(request, user_id, interaction.channel_id)
    await _send_report(interaction.followup.send, reply)


async def _handle_status(client: RogerClient, interaction: discord.Interaction) -> None:
    # Owner-only, read-only, ephemeral — a deterministic ops readout, no LLM spend.
    if interaction.user.id != client.settings.owner_id:
        await interaction.response.send_message(CANNED_DENY, ephemeral=True)
        return
    guild = client.get_guild(client.settings.guild_id)
    await interaction.response.defer(thinking=True, ephemeral=True)
    body = await gather_status(store=client.store, settings=client.settings, guild=guild)
    body += f"\n{review.access_status(client)}\n{moderation.status(guild)}"
    for part in _chunk(body, limit=1980):
        await interaction.followup.send(
            f"```\n{part}\n```", ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


async def _handle_chat(
    client: RogerClient, interaction: discord.Interaction, message: str
) -> None:
    with request_context():
        try:
            # Ambient on demand — open to anyone, no owner gate; ambient has no tools or authority.
            await interaction.response.defer(thinking=True)
            reply = await handle_ambient(
                content=message,
                user_id=interaction.user.id,
                channel_id=interaction.channel_id,
                llm=client.llm,
                store=client.store,
                limiter=client.ambient_limiter,
            )
            await _send_chunked(interaction.followup.send, reply or "…")
        except Exception:
            log.exception("ambient request failed for user %s", interaction.user.id)
            raise


# --------------------------------------------------------------------------- entrypoint


async def main() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    store = await Store(settings.db_path).open()
    llm = LLM(settings, store)
    client = RogerClient(settings, store, llm)
    try:
        await client.start(settings.discord_token)
    finally:
        await client.close()
        await store.close()


if __name__ == "__main__":
    asyncio.run(main())
