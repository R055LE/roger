"""One owner task per conversation. No saved tool calls are executable."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from roger.tools.guard import GuardError

SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_work (
    conversation TEXT PRIMARY KEY,
    owner INTEGER NOT NULL,
    guild INTEGER NOT NULL,
    objective TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '',
    actions TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'draft',
    due INTEGER,
    delivery TEXT,
    updated REAL NOT NULL
);
"""


def reminder_time(value: str, zone: str) -> int:
    try:
        date = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(zone))
    except ValueError as exc:
        raise GuardError(f"Use YYYY-MM-DD HH:MM in {zone}.") from exc
    if date.utcoffset() != date.replace(fold=1).utcoffset():
        raise GuardError("That time is skipped or repeated. Choose another time.")
    if date.timestamp() <= time.time():
        raise GuardError("Choose a time in the future.")
    return int(date.timestamp())


class Work:
    def __init__(self, db: aiosqlite.Connection, owner: int, guild: int):
        self.db = db
        self.owner = owner
        self.guild = guild

    async def get(self, key: str) -> dict | None:
        cur = await self.db.execute(
            "SELECT * FROM admin_work WHERE conversation=? AND owner=? AND guild=?",
            (key, self.owner, self.guild),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def outstanding(self) -> list[dict]:
        cur = await self.db.execute(
            "SELECT conversation,objective,due,delivery FROM admin_work "
            "WHERE owner=? AND guild=? AND state IN ('open','running') "
            "ORDER BY due IS NULL, due, updated DESC", (self.owner, self.guild),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def ensure(self, key: str, objective: str) -> dict:
        await self.db.execute(
            "INSERT OR IGNORE INTO admin_work(conversation,owner,guild,objective,updated) "
            "VALUES(?,?,?,?,?)", (key, self.owner, self.guild, objective[:350], time.time()),
        )
        await self.db.commit()
        row = await self.get(key)
        if not row or row["state"] in ("complete", "cancelled"):
            raise GuardError("Task closed. Start a new conversation.")
        return row

    async def update(self, key: str, **changes: Any) -> None:
        # Column names are internal keyword arguments, never model-supplied fields.
        fields = ", ".join(f"{name}=?" for name in changes)
        cur = await self.db.execute(
            f"UPDATE admin_work SET {fields}, updated=? "  # noqa: S608
            "WHERE conversation=? AND owner=? AND guild=? AND state IN ('draft','open','running')",
            (*changes.values(), time.time(), key, self.owner, self.guild),
        )
        await self.db.commit()
        if not cur.rowcount:
            raise GuardError("This task is closed or unavailable.")

    async def claim(self, key: str, due: int) -> bool:
        cur = await self.db.execute(
            "UPDATE admin_work SET delivery='unconfirmed' WHERE conversation=? AND owner=? "
            "AND guild=? AND due=? AND due<=? AND delivery='pending'",
            (key, self.owner, self.guild, due, time.time()),
        )
        await self.db.commit()
        return cur.rowcount == 1


class Checkpoint:
    def __init__(self, work: Work, key: str):
        self.work = work
        self.key = key
        self.actions: dict[str, str] = {}
        self.keep = False

    async def start(self, request: str) -> str:
        row = await self.work.ensure(self.key, request)
        self.keep = row["state"] != "draft"
        self.actions = json.loads(row["actions"])
        if not self.keep:
            row["objective"] = request[:350]
        await self.work.update(self.key, state="running", progress=request[:600],
                               objective=row["objective"])
        return json.dumps({
            "objective": row["objective"], "notes": row["notes"], "previous": row["progress"],
            "actions": list(self.actions.values())[-20:],
        })

    async def finish(self, answer: str) -> None:
        await self.work.update(
            self.key, state="open" if self.keep else "draft", progress=answer[:800],
        )

    async def before(self, name: str, args: dict) -> str:
        signature = hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
        if signature in self.actions:
            raise GuardError("Already attempted. Check live state. " + self.actions[signature])
        refs = {k: v for k, v in args.items()
                if k in ("channel", "member", "role", "name", "post", "forum", "message")}
        self.actions[signature] = f"{name} {str(refs)[:240]}: outcome unknown"
        await self.work.update(self.key, actions=json.dumps(self.actions))
        return signature

    async def after(self, signature: str, result: dict | None) -> None:
        if result is None:
            del self.actions[signature]
        else:
            target = self.actions[signature].removesuffix("outcome unknown")
            self.actions[signature] = target + "done " + json.dumps(result, default=str)[:450]
        await self.work.update(self.key, actions=json.dumps(self.actions))
