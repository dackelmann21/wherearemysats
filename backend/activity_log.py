"""Activity log: one central helper for user actions and background runs (FEAT-LOG-1).

The log documents changes; it is never a source of truth. Evaluator, inventory,
ownership and report code never import this module's readers.

User actions (category ``USER``)
--------------------------------
An endpoint opens a :func:`tracked` scope and registers *watches* on the rows it
is about to change. A watch is a SQL query that returns one row per object
(column ``ref`` = ``object_ref``, the other columns = the logged fields). Its
baseline is read before the change. Right before every commit made by the same
request (``Database``'s connections call :func:`before_commit`; isolated
``aiosqlite`` connections use :func:`commit`), the query runs again on the
committing connection, inside the open transaction. Every object whose fields
differ gets one entry, inserted into that same transaction:

* a rolled-back change is never committed, so its entry is never written;
* a rejected request (4xx) changes nothing, so the diff is empty: no entry;
* a request that changes nothing (same values again) writes no entry.

Free-text fields (notes, comments, labels) are never logged with content: the
entry says ``"<field>": "changed"`` / ``"set"`` instead.

Bulk actions add a summary entry with counts (:meth:`Scope.summary`). Single
entries are limited to :data:`BULK_DETAIL_LIMIT` per watch; above it only the
summary names the total.

Background runs (category ``JOB``)
----------------------------------
:func:`job_started` / :func:`job_finished` write one entry each at the start
and the end of a run (result ``OK`` / ``FAILED`` with the reason), committed on
their own. They never carry an xpub or descriptor, not even shortened.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from backend.version import APP_VERSION

logger = logging.getLogger("lineage.activity")

USER, JOB = "USER", "JOB"
OK, FAILED = "OK", "FAILED"

# Single entries per watch of one bulk action; above it the summary entry
# carries the total (FEAT-LOG-1 point 4).
BULK_DETAIL_LIMIT = 200

# Free text is logged as "changed" / "set" only, never with its content.
FREE_TEXT_FIELDS = frozenset({"notes", "note", "comment", "label"})

_MAX_TEXT = 300

INSERT_SQL = (
    "INSERT INTO activity_log (created_at, category, action, object_type, object_ref,"
    " old_value, new_value, result, summary, app_version)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _short(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_TEXT:
        return value[:_MAX_TEXT] + "…"
    return value


def _json(value: Optional[dict]) -> Optional[str]:
    if value is None:
        return None
    return json.dumps({k: _short(v) for k, v in value.items()}, sort_keys=True,
                      separators=(",", ":"), default=str)


@dataclass
class Entry:
    category: str
    action: str
    summary: str
    object_type: Optional[str] = None
    object_ref: Optional[str] = None
    old_value: Optional[dict] = None
    new_value: Optional[dict] = None
    result: Optional[str] = None

    def params(self) -> tuple:
        return (_now(), self.category, self.action, self.object_type,
                None if self.object_ref is None else str(self.object_ref),
                _json(self.old_value), _json(self.new_value), self.result,
                _short(self.summary), APP_VERSION)


async def insert(conn, entry: Entry) -> None:
    """Insert without committing (the caller's transaction decides)."""
    await conn.execute(INSERT_SQL, entry.params())


def _connection(target):
    """A ``Database`` or a raw aiosqlite connection -> the connection."""
    return getattr(target, "db", None) or target


# ---------------------------------------------------------------------------
# Diff watches (user actions)
# ---------------------------------------------------------------------------

Summarize = Callable[[str, str, Optional[dict], Optional[dict]], str]


def _verb(kind: str) -> str:
    return {"created": "created", "deleted": "deleted", "changed": "changed"}[kind]


def display_ref(ref: str) -> str:
    return f"#{ref}" if str(ref).isdigit() else str(ref)


def _redact(values: Optional[dict], marker: str) -> Optional[dict]:
    if values is None:
        return None
    out = {}
    for key, value in values.items():
        if key in FREE_TEXT_FIELDS:
            if value not in (None, ""):
                out[key] = marker
        else:
            out[key] = value
    return out


@dataclass
class Watch:
    # One action code, or {"created"|"deleted"|"changed": code}; a kind
    # missing from the mapping is not logged by this watch.
    action: Any
    object_type: str
    sql: str
    params: tuple = ()
    summarize: Optional[Summarize] = None
    label: Optional[str] = None
    ignore: frozenset = frozenset()
    once: bool = False
    before: dict = field(default_factory=dict)
    done: set = field(default_factory=set)
    emitted: int = 0
    total: int = 0
    kinds: dict = field(default_factory=dict)

    async def snapshot(self, conn) -> dict:
        """``{key: (ref, fields)}``; ``key`` defaults to ``ref`` (column ``key``
        when one object_ref has several rows, e.g. evidence per source)."""
        cursor = await conn.execute(self.sql, self.params)
        result = {}
        for row in await cursor.fetchall():
            data = dict(row)
            ref = str(data.pop("ref"))
            key = str(data.pop("key", ref))
            result[key] = (ref, {k: v for k, v in data.items() if k not in self.ignore})
        return result

    def diff(self, after: dict) -> list[tuple[str, str, Optional[dict], Optional[dict]]]:
        changes = []
        self._last_keys = []
        for key in sorted(set(self.before) | set(after)):
            ref = (after.get(key) or self.before.get(key))[0]
            old = self.before[key][1] if key in self.before else None
            new = after[key][1] if key in after else None
            if old == new or (self.once and key in self.done):
                continue
            kind = "created" if old is None else "deleted" if new is None else "changed"
            if isinstance(self.action, dict) and kind not in self.action:
                continue
            if old is None:
                changes.append(("created", ref, None, _redact(new, "set")))
            elif new is None:
                changes.append(("deleted", ref, _redact(old, "set"), None))
            else:
                keys = [k for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)]
                o = {k: old.get(k) for k in keys if k not in FREE_TEXT_FIELDS}
                n = {k: new.get(k) for k in keys if k not in FREE_TEXT_FIELDS}
                for k in keys:
                    if k in FREE_TEXT_FIELDS:
                        n[k] = "changed"
                changes.append(("changed", ref, o, n))
            self._last_keys.append(key)
        return changes

    def action_for(self, kind: str) -> str:
        return self.action[kind] if isinstance(self.action, dict) else self.action

    def entry(self, kind, ref, old, new) -> Entry:
        if self.summarize is not None:
            text = self.summarize(kind, ref, old, new)
        else:
            name = self.label or self.object_type.replace("_", " ").lower().capitalize()
            text = f"{name} {display_ref(ref)} {_verb(kind)}"
            if kind == "changed" and new:
                text += ": " + ", ".join(sorted(new))
        return Entry(USER, self.action_for(kind), text, self.object_type, ref, old, new)


class Scope:
    """The watches and staged entries of one request."""

    def __init__(self) -> None:
        self.owners = {asyncio.current_task()}
        self.watches: list[Watch] = []
        self.staged: list[Entry] = []
        self.summaries: list[Callable[["Scope"], Optional[Entry]]] = []
        self.finals: list[Entry] = []
        self.written = 0

    async def watch(self, target, action: Any, object_type: str, sql: str, params: Iterable = (),
                    summarize: Optional[Summarize] = None, label: Optional[str] = None,
                    ignore: Iterable[str] = (), once: bool = False) -> Watch:
        """Register a watch; its baseline is read now (before the change).

        ``once``: only the first committed change is logged (e.g. the user's
        classification, not the re-walk that follows it in later commits)."""
        w = Watch(action, object_type, sql, tuple(params), summarize, label, frozenset(ignore), once)
        w.before = await w.snapshot(_connection(target))
        self.watches.append(w)
        return w

    def stage(self, entry: Entry) -> None:
        """An entry written with the next commit of this request. Without a
        commit (nothing changed, e.g. a 409 answer) it is dropped."""
        self.staged.append(entry)

    def after(self, entry: Entry) -> None:
        """An entry for a change outside the database (e.g. node settings),
        written when the scope closes without an exception."""
        self.finals.append(entry)

    def summary(self, builder: Callable[["Scope"], Optional[Entry]]) -> None:
        """A bulk summary, built and written when the scope closes successfully."""
        self.summaries.append(builder)

    def changes(self) -> int:
        return sum(w.total for w in self.watches)

    def adopt(self) -> None:
        """Let the current (child) task's commits flush this scope as well."""
        self.owners.add(asyncio.current_task())


_scope: contextvars.ContextVar[Optional[Scope]] = contextvars.ContextVar("activity_scope", default=None)


def current() -> Optional[Scope]:
    return _scope.get()


def adopt() -> None:
    """Called by a child task that commits on behalf of the request (e.g. the
    wallet discovery import task, which survives an HTTP disconnect)."""
    scope = _scope.get()
    if scope is not None:
        scope.adopt()


@asynccontextmanager
async def tracked(db=None):
    """Scope of one user action. ``db`` (a ``Database``) receives the bulk
    summaries when the block ends without an exception."""
    scope = Scope()
    token = _scope.set(scope)
    try:
        yield scope
        scope.staged = []  # never committed: nothing changed
        entries = [e for e in (build(scope) for build in scope.summaries) if e is not None]
        entries += scope.finals
        if entries and db is not None:
            await write(db, *entries)
    finally:
        _scope.reset(token)


async def before_commit(conn) -> Optional[Callable[[], None]]:
    """Insert the entries of the current request's changes into the open
    transaction of ``conn``. Returns the callback that advances the baselines
    once the commit succeeded (``None`` when nothing is tracked)."""
    scope = _scope.get()
    if scope is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    if task not in scope.owners:
        return None
    advanced = []
    staged = list(scope.staged)
    for w in scope.watches:
        after = await w.snapshot(conn)
        changes = w.diff(after)
        keys = list(w._last_keys)
        written = 0
        for kind, ref, old, new in changes:
            if w.emitted + written < BULK_DETAIL_LIMIT:
                await insert(conn, w.entry(kind, ref, old, new))
                written += 1
        advanced.append((w, after, written, changes, keys))
    for entry in staged:
        await insert(conn, entry)

    def confirm() -> None:
        for w, after, written, changes, keys in advanced:
            w.before = after
            if w.once:
                w.done.update(keys)
            w.emitted += written
            w.total += len(changes)
            for kind, *_ in changes:
                w.kinds[kind] = w.kinds.get(kind, 0) + 1
        scope.written += sum(a[2] for a in advanced) + len(staged)
        del scope.staged[:len(staged)]

    return confirm


async def commit(conn) -> None:
    """Commit a raw aiosqlite connection with the current request's entries."""
    confirm = await before_commit(conn)
    await conn.commit()
    if confirm is not None:
        confirm()


def bulk_summary(action: str, object_type: str, text: str,
                 counts: Optional[dict] = None, object_ref: Optional[str] = None) -> Entry:
    return Entry(USER, action, text, object_type, object_ref, None, counts)


def detail_note(watch: Watch) -> str:
    if watch.total > BULK_DETAIL_LIMIT:
        return f" (first {BULK_DETAIL_LIMIT} listed individually)"
    return ""


# ---------------------------------------------------------------------------
# Direct writes (background runs, changes outside the database)
# ---------------------------------------------------------------------------


async def write(target, *entries: Entry) -> None:
    """Insert and commit at once (own transaction)."""
    conn = _connection(target)
    for entry in entries:
        await insert(conn, entry)
    await conn.commit()


async def safe_write(target, *entries: Entry) -> None:
    """``write`` for background runs: a log failure never fails the run."""
    try:
        await write(target, *entries)
    except Exception:  # noqa: BLE001 - logging must not break the run
        logger.warning("activity log entry could not be written (%s)",
                       ", ".join(e.action for e in entries))


async def job_started(target, action: str, summary: str, object_type: Optional[str] = None,
                      object_ref: Optional[str] = None, details: Optional[dict] = None) -> None:
    await safe_write(target, Entry(JOB, action, summary, object_type, object_ref, None,
                                   dict(details or {}, phase="START")))


async def job_finished(target, action: str, summary: str, ok: bool = True,
                       object_type: Optional[str] = None, object_ref: Optional[str] = None,
                       details: Optional[dict] = None) -> None:
    await safe_write(target, Entry(JOB, action, summary, object_type, object_ref, None,
                                   dict(details or {}, phase="END"), OK if ok else FAILED))
