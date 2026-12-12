"""Background runs and clearing the activity log exclude each other (FEAT-LOG-2b).

Clearing holds the SQLite write lock for the delete and the following VACUUM:
measured about 3 s for a 200 MB and 14-17 s for a 1 GB database (report
FEAT-LOG-2b). Other writers wait only for their ``busy_timeout`` (5 s), so a
background run writing in that window would stop with "database is locked".

Therefore, in this process:

* clearing is refused (409, nothing removed) while a background run is active;
* a background run that is started while the log is being cleared is refused
  (409, ``ClearInProgress``); the analysis worker, which takes queued jobs,
  waits instead until the clear is done.

There is no common job manager in WAMS; every run registers here for its
whole duration. Thread-safe: the re-run of all traces and the analysis jobs
run in their own threads. In memory only, like the runs themselves.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
from contextlib import contextmanager
from typing import Callable, Coroutine, Iterator

CLEARING_MESSAGE = "The activity log is being cleared. Try again in a moment."
BUSY_WHILE_CLEARING = "The activity log is being cleared. Please retry in a moment."

INVENTORY_RECHECK = "Inventory recheck"
REUSE_CHECK = "Address reuse check"
TRACES_RERUN = "Re-run of all traces"
TRACE_RECHECK = "Trace re-check"
ANALYSIS_JOB = "Analysis job"
WALLET_DISCOVERY = "Wallet discovery scan"
ADDRESS_SCAN = "Address discovery scan"
EXPORT = "Export"


class ClearInProgress(Exception):
    """A background run may not start while the activity log is cleared."""

    status = 409

    def __init__(self) -> None:
        super().__init__(CLEARING_MESSAGE)


class RunsActive(Exception):
    """The activity log may not be cleared while background runs are active."""

    def __init__(self, names: list[str]) -> None:
        self.names = names
        what = ", ".join(names) if names else "Clearing the activity log"
        verb = "is" if len(names) <= 1 else "are"
        super().__init__(f"{what} {verb} running. Wait until it has finished, then clear the log. "
                         "Nothing was removed.")


_cond = threading.Condition()
_active: dict[int, str] = {}
_tokens = itertools.count(1)
_clearing = False


def enter(name: str) -> int:
    """Register a run; ``ClearInProgress`` while the log is being cleared."""
    with _cond:
        if _clearing:
            raise ClearInProgress()
        token = next(_tokens)
        _active[token] = name
        return token


def wait_and_enter(name: str) -> int:
    """Like ``enter``, but wait until a running clear is done (worker threads)."""
    with _cond:
        _cond.wait_for(lambda: not _clearing)
        token = next(_tokens)
        _active[token] = name
        return token


def leave(token: int) -> None:
    with _cond:
        _active.pop(token, None)


def ensure_not_clearing() -> None:
    with _cond:
        if _clearing:
            raise ClearInProgress()


@contextmanager
def run(name: str) -> Iterator[None]:
    """A run inside one request (e.g. the synchronous trace re-check)."""
    token = enter(name)
    try:
        yield
    finally:
        leave(token)


def task(name: str, make: Callable[[], Coroutine]) -> asyncio.Task:
    """``asyncio.create_task(make())`` registered for the task's lifetime;
    the coroutine is only created once the run is allowed."""
    token = enter(name)
    try:
        created = asyncio.create_task(make())
    except BaseException:
        leave(token)
        raise
    created.add_done_callback(lambda _task: leave(token))
    return created


def active() -> list[str]:
    with _cond:
        return sorted(set(_active.values()))


def is_clearing() -> bool:
    with _cond:
        return _clearing


@contextmanager
def clearing() -> Iterator[None]:
    """Exclusive section for clearing; ``RunsActive`` while runs are active
    or another clear is running."""
    global _clearing
    with _cond:
        if _clearing:
            raise RunsActive([])
        if _active:
            raise RunsActive(sorted(set(_active.values())))
        _clearing = True
    try:
        yield
    finally:
        with _cond:
            _clearing = False
            _cond.notify_all()
