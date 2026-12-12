"""Activity log API (FEAT-LOG-1 point 7): read-only, paged, filtered.

There is no endpoint to change or delete single entries (append-only log). The
only write is ``POST /api/activity/clear`` (FEAT-LOG-2): the user clears all
entries or those before a UTC day, confirmed with ``"confirm": "CLEAR"``.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Response

from backend import activity_clear, run_gate

from backend.api.runtime import state

router = APIRouter()


def _day(value: Optional[str], name: str) -> Optional[date]:
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"'{name}' must be a date (YYYY-MM-DD).") from None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _entry(row) -> dict:
    data = dict(row)
    for key in ("old_value", "new_value"):
        try:
            data[key] = json.loads(data[key]) if data[key] else None
        except ValueError:
            data[key] = None
    return data


@router.get("/api/activity")
async def activity_list(
    response: Response,
    category: Optional[Literal["USER", "JOB"]] = None,
    action: Optional[str] = Query(None, max_length=64),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    q: Optional[str] = Query(None, max_length=200),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    """Newest first. ``from`` / ``to``: inclusive UTC days. ``q``: substring of
    ``object_ref`` (TXID, TXID:VOUT, address, ID)."""
    response.headers["Cache-Control"] = "no-store"
    start, end = _day(from_date, "from"), _day(to_date, "to")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="'from' must not be after 'to'.")
    where, params = [], []
    if category:
        where.append("category = ?")
        params.append(category)
    if action and action.strip():
        where.append("action = ?")
        params.append(action.strip().upper())
    if start:
        where.append("created_at >= ?")
        params.append(start.isoformat())
    if end:
        where.append("created_at < ?")
        params.append((end + timedelta(days=1)).isoformat())
    if q and q.strip():
        where.append("object_ref LIKE ? ESCAPE '\\'")
        params.append("%" + _escape_like(q.strip()) + "%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    db = state().db.db
    cursor = await db.execute(f"SELECT COUNT(*) FROM activity_log{clause}", params)
    total = int((await cursor.fetchone())[0])
    cursor = await db.execute(
        f"SELECT * FROM activity_log{clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset))
    items = [_entry(r) for r in await cursor.fetchall()]
    cursor = await db.execute("SELECT DISTINCT action FROM activity_log ORDER BY action")
    actions = [r[0] for r in await cursor.fetchall()]
    return {"items": items, "total": total, "offset": offset, "limit": limit, "actions": actions}


@router.post("/api/activity/clear")
async def activity_clear_log(body: dict = Body(...)) -> dict:
    """Clear the activity log (FEAT-LOG-2). ``{"scope": "all"}`` or
    ``{"scope": "before", "before": "YYYY-MM-DD"}`` (UTC day, entries strictly
    before it), plus ``"confirm": "CLEAR"``. Any invalid request is 400 and
    removes nothing. Writes exactly one ``ACTIVITY_LOG_CLEARED`` entry."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object.")
    unknown = sorted(set(body) - {"scope", "before", "confirm"})
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown field(s): {', '.join(unknown)}.")
    if body.get("confirm") != activity_clear.CONFIRM_WORD:
        raise HTTPException(status_code=400,
                            detail=f"Type {activity_clear.CONFIRM_WORD} to confirm. Nothing was removed.")
    scope = body.get("scope")
    if scope == "all":
        if body.get("before") not in (None, ""):
            raise HTTPException(status_code=400, detail="'before' is only allowed with scope 'before'.")
        before = None
    elif scope == "before":
        raw = body.get("before")
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(status_code=400, detail="'before' must be a date (YYYY-MM-DD).")
        before = _day(raw, "before")
    else:
        raise HTTPException(status_code=400, detail="'scope' must be 'all' or 'before'.")
    db = state().db
    # FEAT-LOG-2b: never while a background run is active, and no run starts
    # while the log is cleared (backend/run_gate.py).
    try:
        with run_gate.clearing():
            return await activity_clear.clear(db.path, before, shared=db.db)
    except run_gate.RunsActive as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
