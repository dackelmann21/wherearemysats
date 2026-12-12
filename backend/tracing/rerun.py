"""Re-run all saved traces with the current code and data (FIX-TRACE-1).

Only derived results are recomputed: each trace's edges (``trace_edges``) and
status, plus the analysis-job ledger row of an analysis trace. User input
(classifications, Known Address Registry, Acquisitions, No-Acquisition
decisions, Exits, annotations, custody decisions, reverse continuation seeds)
is read, never written by the re-run itself; the walks keep their existing
write behaviour (blockchain fact cache, outpoint spend state).

Mechanism: one run at a time on its own OS thread with its own asyncio loop,
Database connection, RPC client and TraceEngine - the same isolation the
analysis worker uses. The request only starts the run and returns 202; the
browser polls the in-memory run state. The run never touches the request-path
engine, so the request path's shared transaction objects are never mutated
(P4-N1).

Per trace: a trace with a queued/running analysis job is skipped (reported as
failed, nothing touched). Otherwise its result is snapshotted, recomputed and
compared. A failure (node not reachable, transaction not found, ...) restores
the snapshot, is recorded with its reason, and the run continues with the next
trace.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from backend import activity_log as activity
from backend import run_gate
from backend.config import Settings
from backend.models.schemas import TraceMode
from backend.persistence.database import Database
from backend.rpc.bitcoin import NODE_UNREACHABLE_MESSAGE, NodeUnreachableError, RpcError
from backend.rpc.configured import ConfiguredBitcoinRPCClient
from backend.tracing.engine import TraceEngine
from backend.worker import build_walker, sanitize_error_message

logger = logging.getLogger("lineage.trace_rerun")

ANALYSIS_MODES = (
    TraceMode.BLOCKCHAIN_ANALYSIS,
    TraceMode.BLOCKCHAIN_ANALYSIS_REVERSE,
    TraceMode.REVERSE_PROVENANCE,
)

ACTIVE_JOB_REASON = "An analysis is already running or queued for this trace; skipped."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def failure_reason(exc: BaseException) -> str:
    """User-facing reason; a node outage is never reported as a missing transaction."""
    if isinstance(exc, NodeUnreachableError):
        return NODE_UNREACHABLE_MESSAGE
    return sanitize_error_message(exc)


class TraceRerunner:
    """Single background re-run of all saved traces, with an in-memory summary."""

    def __init__(
        self,
        settings: Settings,
        db_path: str | None = None,
        rpc_factory: Callable[[Settings], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._db_path = db_path or settings.database_path
        self._rpc_factory = rpc_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = self.idle_state()

    @staticmethod
    def idle_state() -> dict[str, Any]:
        return dict(
            state="IDLE", total=0, processed=0, recomputed=0, changed=0, failed=0,
            failures=[], started_at=None, finished_at=None,
        )

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state, failures=list(self._state["failures"]))

    def running(self) -> bool:
        with self._lock:
            return self._state["state"] == "RUNNING"

    def start(self, traces: list[tuple[int, str]]) -> dict[str, Any] | None:
        """Start a run over ``(trace_id, name)``; ``None`` while one is running."""
        with self._lock:
            if self._state["state"] == "RUNNING":
                return None
            # FEAT-LOG-2b: not while the activity log is cleared (ClearInProgress, 409).
            # Everything after enter() is inside the try, so the registration
            # never outlives a failed start.
            token = run_gate.enter(run_gate.TRACES_RERUN)
            try:
                self._state = dict(self.idle_state(), state="RUNNING", total=len(traces), started_at=_now())
                self._stop.clear()
                self._thread = threading.Thread(
                    target=self._run_sync, args=(list(traces), token), name="trace-rerun", daemon=True
                )
                self._thread.start()
            except BaseException:
                run_gate.leave(token)
                raise
            return dict(self._state, failures=[])

    def shutdown(self, timeout: float | None = None) -> None:
        """Stop after the current trace (application shutdown)."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # ------------------------------------------------------------------

    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._state.update(changes)

    def _record(self, *, recomputed: bool, changed: bool = False,
                failure: dict[str, Any] | None = None) -> None:
        with self._lock:
            s = self._state
            s["processed"] += 1
            s["recomputed"] += int(recomputed)
            s["changed"] += int(changed)
            if failure is not None:
                s["failed"] += 1
                s["failures"].append(failure)

    def _run_sync(self, traces: list[tuple[int, str]], token: int | None = None) -> None:
        try:
            asyncio.run(self._run(traces))
        except Exception as exc:  # pragma: no cover - defensive only
            logger.exception("trace re-run crashed")
            self._update(error=sanitize_error_message(exc))
        finally:
            self._update(state="COMPLETE", finished_at=_now())
            if token is not None:
                run_gate.leave(token)

    async def _run(self, traces: list[tuple[int, str]]) -> None:
        db = Database(self._db_path)
        await db.connect()
        rpc = self._rpc_factory(self.settings) if self._rpc_factory else ConfiguredBitcoinRPCClient(self.settings)
        # FEAT-LOG-1: start and end of the run, counts only.
        await activity.job_started(db, "TRACES_RERUN_ALL_RUN",
                                   f"Re-run of all traces started ({len(traces)} traces)",
                                   details={"total": len(traces)})
        try:
            engine = TraceEngine(db, rpc, max_depth=self.settings.max_trace_depth)
            for trace_id, name in traces:
                if self._stop.is_set():
                    break
                await self._rerun_one(db, engine, trace_id, name)
            s = self.state()
            stopped = self._stop.is_set() and s["processed"] < s["total"]
            await activity.job_finished(
                db, "TRACES_RERUN_ALL_RUN",
                f"Re-run of all traces {'stopped' if stopped else 'complete'}: {s['processed']} of "
                f"{s['total']} processed, {s['recomputed']} recomputed, {s['changed']} changed, "
                f"{s['failed']} failed", ok=not stopped and not s["failed"],
                details={k: s[k] for k in ("total", "processed", "recomputed", "changed", "failed")})
        except Exception as exc:
            await activity.job_finished(db, "TRACES_RERUN_ALL_RUN",
                                        f"Re-run of all traces failed: {sanitize_error_message(exc)}", ok=False)
            raise
        finally:
            await db.close()
            if self._rpc_factory is None:
                await rpc.close()

    async def _rerun_one(self, db: Database, engine: TraceEngine, trace_id: int, name: str) -> None:
        trace = await db.get_trace(trace_id)
        if trace is None:  # deleted since the run started
            self._record(recomputed=False)
            return
        failure = dict(trace_id=trace_id, name=name)
        if await db.has_active_analysis_job(trace_id):
            self._record(recomputed=False, failure=dict(failure, reason=ACTIVE_JOB_REASON))
            return
        edges = await db.get_edges(trace_id)
        before = await result_snapshot(db, trace_id)
        is_analysis = trace.trace_mode in ANALYSIS_MODES
        job = await db.create_analysis_job(trace_id, operation="CONTINUE") if is_analysis else None
        try:
            if job is None:
                await engine.continue_trace(trace_id)
            else:
                await db.update_analysis_job_state(job["id"], "RUNNING")
                walker = build_walker(self.settings, engine, trace.trace_mode)
                walk = await walker.rewalk(trace_id)
                followed = await followed_seeds(db, trace, edges)
                if followed:
                    walk = await walker.rewalk(trace_id, extra_seeds=followed)
                if "unresolved" in walk:
                    await db.set_analysis_job_unresolved_count(job["id"], len(set(walk["unresolved"])))
                limited = walk.get("ending_condition", "").endswith("LIMIT_REACHED")
                await db.update_analysis_job_state(job["id"], "LIMIT_REACHED" if limited else "COMPLETE")
        except Exception as exc:  # noqa: BLE001 - one trace must not stop the run
            reason = failure_reason(exc)
            logger.warning("re-run of trace %d failed: %s", trace_id, reason)
            await db.restore_trace_result(trace_id, edges, trace.status, trace.updated_at)
            if job is not None:
                await db.update_analysis_job_state(job["id"], "FAILED", error_summary=reason)
            self._record(recomputed=False, failure=dict(failure, reason=reason))
            return
        self._record(recomputed=True, changed=await result_snapshot(db, trace_id) != before)


async def followed_seeds(db: Database, trace, stored_edges) -> list[tuple[str, int]]:
    """Forward analysis 'follow' anchors are not persisted (reverse modes keep
    theirs in ``trace_reverse_seeds``). After the plain re-walk, every source
    of the previously stored graph the re-walk no longer reaches was such a
    deliberate extension; re-seeding them keeps it."""
    if trace.trace_mode != TraceMode.BLOCKCHAIN_ANALYSIS:
        return []
    reached = {(e.source_txid, e.source_vout) for e in await db.get_edges(trace.id)}
    return sorted({(e.source_txid, e.source_vout) for e in stored_edges} - reached)


async def result_snapshot(db: Database, trace_id: int) -> tuple[Any, ...]:
    """The derived result a re-run may change: status, edges, unresolved count."""
    trace = await db.get_trace(trace_id)
    edges = sorted(
        (e.source_txid, e.source_vout, e.spending_txid, e.destination_txid,
         e.destination_vout, e.hop_number, e.relationship_type)
        for e in await db.get_edges(trace_id)
    )
    unresolved = await db.get_latest_finished_unresolved_count(trace_id)
    return (trace.status if trace else None, edges, unresolved)
