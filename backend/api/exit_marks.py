"""Exit marks router (FEAT-EXIT-1).

Mark / unmark current Wallet Inventory UTXOs for an exit, the "Exit marks"
view with its class preview and coin-control list, the open spending
transactions to confirm, "No exit" and the manual spending TXID. An Exit is
never created here: confirmations go through ``POST /api/exchange-exits``
(the existing Exchange Exit service and all its checks).

Runtime objects are resolved late through :func:`backend.api.runtime.state`.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import activity_watches as watches
from backend.acquisitions import exit_marks
from backend.activity_log import tracked
from backend.api.http_common import ApiError, body, reply
from backend.api.runtime import state
from backend.reporting.read_data import ReadBudgetExceeded
from backend.rpc.bitcoin import NODE_UNREACHABLE_MESSAGE, NodeUnreachableError, RpcError

router = APIRouter()


class Outpoints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outpoints: list[str] = Field(default_factory=list, max_length=1000)


class NoExit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spending_txid: Optional[str] = None
    outpoint: Optional[str] = None


class Spending(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outpoint: str
    spending_txid: str


async def _run(call):
    try:
        return await call()
    except ApiError as exc:
        return reply({"detail": exc.detail}, exc.status)
    except exit_marks.ExitMarkError as exc:
        return reply({"detail": str(exc)}, exc.status)
    except NodeUnreachableError:
        return reply({"detail": NODE_UNREACHABLE_MESSAGE}, 503)
    except ReadBudgetExceeded:
        return reply({"detail": "Exit mark provenance unavailable; please retry."}, 503)
    except RpcError as exc:
        return reply({"detail": f"Bitcoin node error: {exc.message}"}, 503)


@router.get("/api/exit-marks")
async def exit_marks_overview():
    srv = state()
    return await _run(lambda: _reply(exit_marks.overview(srv.db, srv.engine)))


@router.get("/api/exit-marks/summary")
async def exit_marks_summary():
    """Counts only, no node call (dashboard hint)."""
    srv = state()
    return reply(exit_marks.open_counts(await exit_marks.list_marks(srv.db)))


async def _reply(awaitable, status=200):
    return reply(await awaitable, status)


@router.post("/api/exit-marks")
async def exit_marks_mark(request: Request):
    srv = state()

    async def call():
        async with tracked(srv.db) as act:
            await watches.exit_marks(act, srv.db, "EXIT_MARK_SET")
            payload = await body(request, Outpoints, max_bytes=131072)
            return reply({"marked": await exit_marks.mark(srv.db, payload.outpoints)})
    return await _run(call)


@router.post("/api/exit-marks/unmark")
async def exit_marks_unmark(request: Request):
    srv = state()

    async def call():
        async with tracked(srv.db) as act:
            await watches.exit_marks(act, srv.db, "EXIT_MARK_REMOVED")
            payload = await body(request, Outpoints, max_bytes=131072)
            return reply({"unmarked": await exit_marks.unmark(srv.db, payload.outpoints)})
    return await _run(call)


@router.post("/api/exit-marks/spending")
async def exit_marks_spending(request: Request):
    """Manual spending TXID when the node cannot name it (no txospenderindex);
    accepted only when that transaction spends the marked outpoint."""
    srv = state()

    async def call():
        async with tracked(srv.db) as act:
            await watches.exit_marks(act, srv.db, "EXIT_MARK_SPENDING_SET")
            payload = await body(request, Spending)
            await exit_marks.set_spending_txid(srv.db, srv.engine, payload.outpoint, payload.spending_txid)
            return reply({"ok": True})
    return await _run(call)


@router.get("/api/exit-marks/confirmations")
async def exit_marks_confirmations():
    """Open spending transactions of marked UTXOs with the Exit editor
    candidate of exactly that transaction, bulk eligibility and change hint."""
    srv = state()

    async def call():
        return reply(await exit_marks.confirmations(srv.db, srv.engine))
    return await _run(call)


@router.post("/api/exit-marks/no-exit")
async def exit_marks_no_exit(request: Request):
    """"No exit": close the open marks of one spending transaction (or one mark
    whose spender is unknown) without an Exit."""
    srv = state()

    async def call():
        async with tracked(srv.db) as act:
            await watches.exit_marks(act, srv.db, "EXIT_MARK_NO_EXIT")
            payload = await body(request, NoExit)
            if (payload.spending_txid is None) == (payload.outpoint is None):
                raise ApiError("Give either spending_txid or outpoint.")
            return reply({"closed": await exit_marks.close_without_exit(
                srv.db, spending_txid=payload.spending_txid, outpoint=payload.outpoint)})
    return await _run(call)
