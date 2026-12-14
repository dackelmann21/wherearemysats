"""Exit planner router (FEAT-COIN-1). Read-only: no write, no activity entry.

``POST /api/exit-planner/suggest`` proposes whole UTXOs for an amount;
``POST /api/exit-planner/selection`` evaluates the part of it the user ticked;
``GET /api/exit-planner`` delivers the wallets for the filter and the time of
the last recheck. Marking a proposal uses ``POST /api/exit-marks``.

Both POST calls take an optional ``btc_price`` (the one ``POST
/api/btc-price/convert`` answered with, FEAT-COIN-2) and then add fiat estimates.
The price comes with the request, so every answer about one proposal uses the
price it was planned with, also after a new price was saved.

Runtime objects are resolved late through :func:`backend.api.runtime.state`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from backend import btc_price
from backend.acquisitions import exit_planner
from backend.api.http_common import ApiError, body, reply, unavailable
from backend.api.runtime import state
from backend.reporting.read_data import ReadBudgetExceeded

router = APIRouter()


class PlanPrice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: str
    price: str
    entered_at: str

    def parsed(self):
        return btc_price.price_from(self.currency, self.price, self.entered_at)


class SuggestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_sats: StrictInt
    wallets: list[str] = Field(default_factory=list, max_length=200)
    include_mixed: StrictBool = False
    btc_price: PlanPrice | None = None


class SelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_sats: StrictInt
    outpoints: list[str] = Field(max_length=exit_planner.MAX_SELECTION)
    btc_price: PlanPrice | None = None


async def _run(call):
    try:
        return reply(await call())
    except ApiError as exc:
        return reply({"detail": exc.detail}, exc.status)
    except (exit_planner.ExitPlanError, btc_price.PriceError) as exc:
        return reply({"detail": str(exc)}, exc.status)
    except ReadBudgetExceeded as exc:
        return unavailable("Exit planner unavailable", exc)


@router.get("/api/exit-planner")
async def exit_planner_options():
    srv = state()
    return await _run(lambda: exit_planner.options(srv.db))


@router.post("/api/exit-planner/suggest")
async def exit_planner_suggest(request: Request):
    srv = state()

    async def call():
        payload = await body(request, SuggestRequest)
        return await exit_planner.suggest(srv.db, srv.engine, payload.amount_sats, payload.wallets,
                                          payload.include_mixed, payload.btc_price and payload.btc_price.parsed())
    return await _run(call)


@router.post("/api/exit-planner/selection")
async def exit_planner_selection(request: Request):
    srv = state()

    async def call():
        payload = await body(request, SelectionRequest, max_bytes=1_048_576)
        return await exit_planner.selection(srv.db, srv.engine, payload.outpoints, payload.amount_sats,
                                            payload.btc_price and payload.btc_price.parsed())
    return await _run(call)
