"""BTC price router (FEAT-COIN-2): the price the user enters by hand, per currency.

``GET /api/btc-price`` reads the stored prices with their age, ``PUT`` stores
one (activity entry ``BTC_PRICE_SET``), ``POST /api/btc-price/convert`` turns a
fiat amount into sats at the stored price and writes nothing. No price is ever
fetched; see :mod:`backend.btc_price`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from backend import btc_price
from backend.activity_log import tracked
from backend.api.http_common import ApiError, body, reply
from backend.api.runtime import state

router = APIRouter()


class PriceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: str
    price: str


class ConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: str
    amount: str


async def _run(call):
    try:
        return reply(await call())
    except (ApiError, btc_price.PriceError) as exc:
        return reply({"detail": str(exc)}, exc.status)


@router.get("/api/btc-price")
async def btc_price_read():
    srv = state()
    return await _run(lambda: btc_price.overview(srv.db))


@router.put("/api/btc-price")
async def btc_price_set(request: Request):
    srv = state()

    async def call():
        payload = await body(request, PriceRequest)
        currency = btc_price.check_currency(payload.currency)

        def summary(_kind, _ref, old, new):
            before, after = (old or {}).get("price"), (new or {}).get("price")
            if after is None:  # same price entered again: only the time is new
                return f"BTC price {currency} confirmed, unchanged"
            return f"BTC price {currency} set: {before or 'none'} → {after}"
        async with tracked(srv.db) as act:
            await act.watch(srv.db, "BTC_PRICE_SET", "BTC_PRICE",
                            "SELECT ? AS ref, json_extract(value, '$.price') AS price, "
                            "json_extract(value, '$.entered_at') AS entered_at "
                            "FROM (SELECT CASE WHEN json_valid(value) THEN value END AS value FROM settings WHERE key = ?)",
                            (currency, btc_price.setting_key(currency)), summarize=summary)
            await btc_price.save(srv.db, currency, payload.price)
        return await btc_price.overview(srv.db)
    return await _run(call)


@router.post("/api/btc-price/convert")
async def btc_price_convert(request: Request):
    srv = state()

    async def call():
        payload = await body(request, ConvertRequest)
        return await btc_price.convert(srv.db, payload.currency, payload.amount)
    return await _run(call)
