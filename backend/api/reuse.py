"""Address reuse API (FEAT-REUSE-1 point 5).

Read-only except the two check starters:

* ``GET  /api/addresses/reuse``            list with filters (own/foreign, wallet, status), paging
* ``GET  /api/addresses/reuse/check-own``  state of the bulk check of all own addresses
* ``POST /api/addresses/reuse/check-own``  start that bulk check (background, 202)
* ``POST /api/addresses/reuse/check``      check one address on the node (logged)
* ``GET  /api/addresses/reuse/{address}``  status of one address (address view)

The marking is a hint: nothing here touches ownership, inventory or reports.
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.http_common import _check_sensitive
from backend.api.runtime import state
from backend.discovery.scan_coordinator import ScanBusy
from backend.registry.address_validation import is_valid_mainnet_address
from backend.reuse import check, model
from backend.rpc.bitcoin import NodeUnreachableError, RpcError

router = APIRouter()

StatusFilter = Literal["reused", "all", "REUSED_KNOWN", "REUSED_VERIFIED", "SINGLE_USE_VERIFIED", "UNCHECKED"]


class ReuseCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: str = Field(min_length=1, max_length=100)


async def _own(db) -> dict[str, str]:
    cursor = await db.db.execute("SELECT address, wallet_name FROM known_addresses")
    return {r["address"]: r["wallet_name"] or "" for r in await cursor.fetchall()}


def _matches(item: dict, status: str) -> bool:
    if status == "all":
        return True
    if status == "reused":
        return item["status"] in model.REUSED
    return item["status"] == status


@router.get("/api/addresses/reuse")
async def reuse_list(
    response: Response,
    scope: Literal["all", "own", "foreign"] = "all",
    wallet: Optional[str] = Query(None, max_length=200),
    status: StatusFilter = "reused",
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    """Reused addresses first by count. ``summary`` counts reused own and
    foreign addresses (the Wallet Inventory counter)."""
    response.headers["Cache-Control"] = "no-store"
    db = state().db
    own = await _own(db)
    local = await model.local_counts(db, minimum=2)
    checked = await model.checks(db)
    candidates = set(local) | set(checked)
    if status in ("all", "UNCHECKED") and scope != "foreign":
        candidates |= set(own)
    # The bulk query returns counts from 2 only; exact counts for the rest.
    below = [a for a in candidates if a not in local]
    counts = {**(await model.local_counts(db, below) if below else {}), **local}
    items = []
    summary = {"own_reused": 0, "foreign_reused": 0, "own_addresses": len(own), "own_checked": 0}
    for address in candidates:
        item = model.status(address, counts.get(address, 0), checked.get(address))
        item["own"] = address in own
        item["wallet"] = own.get(address)
        if item["own"] and item["verified_count"] is not None:
            summary["own_checked"] += 1
        if item["status"] in model.REUSED:
            summary["own_reused" if item["own"] else "foreign_reused"] += 1
        if (scope == "own" and not item["own"]) or (scope == "foreign" and item["own"]):
            continue
        if wallet and item["wallet"] != wallet:
            continue
        if _matches(item, status):
            items.append(item)
    items.sort(key=lambda i: (-i["count"], i["address"]))
    return {"items": items[offset:offset + limit], "total": len(items), "offset": offset, "limit": limit,
            "summary": summary}


@router.get("/api/addresses/reuse/check-own")
async def reuse_check_own_status(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return state().reuse_runner().status()


@router.post("/api/addresses/reuse/check-own", status_code=202)
async def reuse_check_own_start() -> dict:
    """Bulk check of all own addresses (background run, REUSE_CHECK_RUN).
    Foreign addresses are never checked in bulk."""
    try:
        return state().reuse_runner().start()
    except check.ReuseCheckUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/addresses/reuse/check")
async def reuse_check_address(payload: ReuseCheckRequest) -> dict:
    """Check one address on the own node / local Electrs (REUSE_CHECK_ADDRESS)."""
    srv = state()
    address = payload.address.strip()
    _check_sensitive(address, "address")
    if not is_valid_mainnet_address(address):
        raise HTTPException(status_code=400, detail="Not a valid mainnet Bitcoin address.")
    try:
        result = await check.check_address(srv.db, srv.rpc_client, srv.electrs_client, address)
    except ScanBusy as exc:
        raise HTTPException(status_code=409, detail=check.SCAN_BUSY) from exc
    except check.ReuseCheckUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (NodeUnreachableError, RpcError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=check.failure_message(exc)) from exc
    return await _with_owner(srv.db, result)


async def _with_owner(db, item: dict) -> dict:
    cursor = await db.db.execute("SELECT wallet_name FROM known_addresses WHERE address = ?", (item["address"],))
    row = await cursor.fetchone()
    return dict(item, own=row is not None, wallet=row["wallet_name"] if row else None)


@router.get("/api/addresses/reuse/{address}")
async def reuse_address(address: str, response: Response) -> dict:
    """Status of one address with both values (the address view)."""
    response.headers["Cache-Control"] = "no-store"
    address = address.strip()
    if not address or len(address) > 100:
        raise HTTPException(status_code=400, detail="Invalid address.")
    db = state().db
    return await _with_owner(db, (await model.statuses(db, [address]))[address])
