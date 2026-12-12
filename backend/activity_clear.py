"""Clearing the activity log by the user (FEAT-LOG-2, owner decision 2026-12-11).

The only way entries leave the log. Single entries are never changed or
deleted, and nothing deletes entries automatically.

One transaction on an isolated connection (like ``Database.write_transaction``):

1. ``BEGIN IMMEDIATE``, count the entries in scope;
2. insert the guard row (``activity_log_clear_guard``): the DELETE trigger lets
   a DELETE through only while it exists;
3. delete the entries, remove the guard row again;
4. write exactly one entry ``ACTIVITY_LOG_CLEARED`` (scope, date, count);
5. commit. Any error before the commit rolls everything back, so the guard row
   is never committed and the log is never left empty or half cleared.

Removed content must not stay in free pages of the database file. Two steps:

* ``PRAGMA secure_delete = ON`` on the clear connection: SQLite overwrites the
  deleted cells and every page it frees with zeros, in the table and in its
  indexes, inside the clear transaction.
* ``VACUUM`` right after the commit, on the same isolated connection. It is
  needed because secure_delete does not reach copies written *before* the
  clear: when a b-tree page split during an earlier insert, SQLite left the old
  cell bytes in the unused area of the page (measured: the root page of
  ``activity_log`` kept removed addresses). VACUUM rebuilds every page.
  It runs on its own connection, like ``Database.write_transaction``, never on
  the shared connection; other writers wait for it (``busy_timeout``). Readers
  are not blocked (WAL). If it cannot run (e.g. busy), the entries stay removed,
  the answer says ``file_compacted: false`` and the UI shows a hint; clearing
  again (even with nothing in scope) repeats it.
* ``PRAGMA wal_checkpoint(TRUNCATE)`` then writes the rebuilt pages into the
  database file and empties the ``-wal`` file, which also drops older WAL
  frames that still held the entries.

In WAL mode VACUUM writes the rebuilt file into the WAL first; the old pages of
the database file (with the removed entries) are only overwritten by the
checkpoint. A connection that still reads an older snapshot (an open read
transaction or an unfinished statement) keeps the checkpoint from copying the
newer frames. SQLite reports that in the result ``(busy, log, checkpointed)``,
not as an error (FEAT-LOG-2b). The file counts as compacted only when VACUUM
succeeded **and** the checkpoint was complete: ``busy == 0``, ``log ==
checkpointed`` and the ``-wal`` file is empty afterwards. An incomplete
checkpoint is retried for at most ``CHECKPOINT_SECONDS``; then the clear
reports ``file_compacted: false`` and blocks nothing further. The next complete
checkpoint (automatic once the WAL holds 1000 pages, or when the application
stops) overwrites the old pages; see docs/ACTIVITY_LOG.md.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from datetime import date
from typing import Optional

import aiosqlite

from backend import activity_log as activity

logger = logging.getLogger("lineage.activity")

ACTION = "ACTIVITY_LOG_CLEARED"  # literal also in clear(): completeness test
CONFIRM_WORD = "CLEAR"
# Incomplete WAL checkpoint after the VACUUM (a reader holds an older snapshot):
# retried with a short busy wait per attempt, for at most this long in total.
CHECKPOINT_SECONDS = 5.0
CHECKPOINT_BUSY_MS = 1000


def _plural(n: int) -> str:
    return f"{n} entry" if n == 1 else f"{n} entries"


def summary_text(removed: int, before: Optional[date]) -> str:
    if before is None:
        return f"Activity log cleared: {_plural(removed)} removed"
    # FEAT-LOG-2b: the boundary is the start of the UTC day, stated as such.
    return f"Activity log cleared: {_plural(removed)} before 00:00 UTC on {before.isoformat()} removed"


def _scope(before: Optional[date]) -> tuple[str, tuple]:
    if before is None:
        return "", ()
    # created_at is ISO 8601 UTC; "2026-12-11T..." sorts after "2026-12-11".
    return " WHERE created_at < ?", (before.isoformat(),)


def _wal_size(db_path: str) -> int:
    try:
        return os.path.getsize(db_path + "-wal")
    except FileNotFoundError:
        return 0


async def _release_idle_statement(shared) -> None:
    """aiosqlite keeps the last operation of a connection, with its cursor,
    until the next one. A statement left unfinished there (``fetchone()`` on a
    query with more rows) keeps its read snapshot while the connection is idle
    and blocks the checkpoint. One finished statement releases it."""
    try:
        async with shared.execute("SELECT 1") as cursor:
            await cursor.fetchall()
    except sqlite3.Error:
        pass


async def _checkpoint(conn, db_path: str, shared=None) -> bool:
    """``wal_checkpoint(TRUNCATE)`` until it is complete, at most
    ``CHECKPOINT_SECONDS``. Complete: not busy, every WAL frame copied into
    the database file, and the ``-wal`` file truncated to 0 bytes."""
    await conn.execute(f"PRAGMA busy_timeout={CHECKPOINT_BUSY_MS}")
    deadline = time.monotonic() + CHECKPOINT_SECONDS
    result = None
    while True:
        if shared is not None:
            await _release_idle_statement(shared)
        cursor = await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        busy, log, checkpointed = result = tuple(await cursor.fetchone())
        if busy == 0 and log == checkpointed and _wal_size(db_path) == 0:
            return True
        if time.monotonic() + 0.1 >= deadline:
            logger.warning("activity log cleared; WAL checkpoint incomplete (busy, log, checkpointed) = %s",
                           result)
            return False
        await asyncio.sleep(0.1)


async def _compact(conn, db_path: str, shared=None) -> bool:
    """VACUUM and complete WAL checkpoint after the committed clear; False when
    either could not complete (the removal itself stays committed)."""
    try:
        await conn.execute("VACUUM")
        return await _checkpoint(conn, db_path, shared)
    except sqlite3.Error:
        logger.warning("activity log cleared; VACUUM / WAL checkpoint failed", exc_info=True)
        return False


async def clear(db_path: str, before: Optional[date] = None, shared=None) -> dict:
    """Remove all entries (``before`` None) or those before the UTC day
    ``before``; returns ``{"removed": N, "entry": {...}}``. ``shared``: the
    application's shared connection, only to release an idle statement before
    the checkpoint (nothing is written on it)."""
    clause, params = _scope(before)
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA secure_delete=ON")
        await conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await conn.execute(f"SELECT COUNT(*) FROM activity_log{clause}", params)
            removed = int((await cursor.fetchone())[0])
            await conn.execute("INSERT INTO activity_log_clear_guard (id) VALUES (1)")
            await conn.execute(f"DELETE FROM activity_log{clause}", params)
            await conn.execute("DELETE FROM activity_log_clear_guard")
            details = {"scope": "all" if before is None else "before", "removed": removed}
            if before is not None:
                details["before"] = before.isoformat()
            entry = activity.Entry(activity.USER, "ACTIVITY_LOG_CLEARED", summary_text(removed, before),
                                   None, None, None, details)
            await activity.insert(conn, entry)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        compacted = await _compact(conn, db_path, shared)
        return {"removed": removed, "summary": entry.summary, "new_value": details,
                "file_compacted": compacted}
    finally:
        await conn.close()
