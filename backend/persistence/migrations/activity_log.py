"""Forward-only v28: activity log of user actions and background runs (FEAT-LOG-1).

Adds the table ``activity_log``. One row per successful user data change or per
start / end of a background run. The log is append-only: triggers reject every
UPDATE and every DELETE, and nothing deletes rows automatically. It is never a
source of truth: no evaluator, inventory, ownership or report code reads it.

The only exception is the user clearing the log (FEAT-LOG-2,
``backend/activity_clear.py``): the DELETE trigger lets a DELETE through only
while the guard table ``activity_log_clear_guard`` holds a row. The clear
function inserts that row and removes it again inside its one transaction, so
the row is never committed and every other DELETE still fails. v28 was changed
for this before 0.23.0 was deployed anywhere; :func:`ensure_clear_guard` brings
a database created by an earlier 0.23.0 build (schema 28/29, old trigger) to
the same state on every connect.

The first row is "Activity log started (v...)"; older history is not back-filled.
"""

_TABLE = """
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('USER', 'JOB')),
    action TEXT NOT NULL,
    object_type TEXT,
    object_ref TEXT,
    old_value TEXT,
    new_value TEXT,
    result TEXT CHECK (result IS NULL OR result IN ('OK', 'FAILED')),
    summary TEXT NOT NULL,
    app_version TEXT NOT NULL
)"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_activity_log_created ON activity_log(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_activity_log_category ON activity_log(category, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_activity_log_action ON activity_log(action, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_activity_log_ref ON activity_log(object_ref)",
)

# FEAT-LOG-2: at most one row, present only inside the clear transaction.
_GUARD = """
CREATE TABLE IF NOT EXISTS activity_log_clear_guard (
    id INTEGER PRIMARY KEY CHECK (id = 1)
)"""

_NO_DELETE = """CREATE TRIGGER IF NOT EXISTS activity_log_no_delete BEFORE DELETE ON activity_log
       WHEN NOT EXISTS (SELECT 1 FROM activity_log_clear_guard)
       BEGIN SELECT RAISE(ABORT, 'activity log is append-only'); END"""

_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS activity_log_no_update BEFORE UPDATE ON activity_log
       BEGIN SELECT RAISE(ABORT, 'activity log is append-only'); END""",
    _NO_DELETE,
)


async def migrate(conn):
    from datetime import datetime, timezone

    from backend.version import APP_VERSION

    await conn.commit()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_TABLE)
        await conn.execute(_GUARD)
        for statement in _INDEXES + _TRIGGERS:
            await conn.execute(statement)
        await conn.execute(
            "INSERT INTO activity_log (created_at, category, action, result, summary, app_version)"
            " VALUES (?, 'JOB', 'ACTIVITY_LOG_STARTED', 'OK', ?, ?)",
            (datetime.now(timezone.utc).isoformat(), f"Activity log started (v{APP_VERSION})", APP_VERSION))
        await conn.execute("PRAGMA user_version = 28")
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


async def ensure_clear_guard(conn):
    """Idempotent, on every connect: guard table and guarded DELETE trigger.

    Only a database migrated by an earlier 0.23.0 build lacks them (0.23.0 was
    not deployed); there the old unconditional trigger is replaced. A leftover
    guard row (impossible after a commit by the clear function) is removed so
    that a DELETE outside the clear function fails again."""
    cursor = await conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'activity_log_no_delete'")
    row = await cursor.fetchone()
    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'activity_log_clear_guard'")
    has_guard = await cursor.fetchone() is not None
    current = row[0] if row else None
    if has_guard and current is not None and "activity_log_clear_guard" in current:
        cursor = await conn.execute("SELECT COUNT(*) FROM activity_log_clear_guard")
        if (await cursor.fetchone())[0] == 0:
            return
    await conn.commit()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_GUARD)
        await conn.execute("DELETE FROM activity_log_clear_guard")
        if current is None or "activity_log_clear_guard" not in current:
            await conn.execute("DROP TRIGGER IF EXISTS activity_log_no_delete")
            await conn.execute(_NO_DELETE)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
