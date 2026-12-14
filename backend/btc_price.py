"""BTC price entered by hand, and the only place that converts with it (FEAT-COIN-2).

WAMS has no price feed: the user reads the price somewhere and enters it. One
price per currency is kept in the ``settings`` table with the time it was
entered. Everything that needs a fiat value (exit planner now, statistics
later) uses this module:

* :func:`read` - the stored :class:`Price` of a currency, or ``None``;
* :func:`to_sats` - fiat amount -> whole sats;
* :func:`to_fiat` - sats -> fiat value, always an estimate at the entered price.

Both round half up (a half away from zero): to whole sats, to 0.01 of the currency.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Context, Decimal

CURRENCIES = ("EUR", "USD")
CHECK_AFTER = timedelta(hours=24)  # older: the view suggests to check the price
SATS_PER_BTC = 100_000_000
MAX_SATS = 21_000_000 * SATS_PER_BTC
# Plausibility only: catches a missing or an extra digit group, never blocks a real price.
MIN_PRICE, MAX_PRICE = Decimal(1_000), Decimal(10_000_000)

_MAX_TEXT = 40
_CENT = Decimal("0.01")
_EXACT = Context(prec=60, rounding=ROUND_HALF_UP)
_PLAIN = re.compile(r"[0-9]+")
_GROUPED = re.compile(r"[1-9][0-9]{0,2}([ .,])[0-9]{3}(?:\1[0-9]{3})*")


class PriceError(Exception):
    """Rejected input (HTTP 400)."""
    status = 400


@dataclass(frozen=True)
class Price:
    currency: str
    price: Decimal
    entered_at: datetime  # UTC, whole seconds

    def view(self) -> dict:
        return {"currency": self.currency, "price": plain(self.price), "entered_at": self.entered_at.isoformat()}


# --- numbers ------------------------------------------------------------------

def plain(value: Decimal) -> str:
    """``92000`` or ``92000.50``: no separators, two decimals unless whole."""
    return f"{value:.0f}" if value == value.to_integral_value() else f"{value:.2f}"


def parse_number(text: str, name: str) -> Decimal:
    """A number as people type it, with at most two decimals.

    Point and comma both work as decimal separator; space, point and comma work
    as thousands separator in complete groups of three. With both of them, the
    last one is the decimal separator. One point or comma followed by exactly
    three digits ("1.234") has two readings and is rejected, never guessed."""
    s = re.sub("[   ]", " ", text).strip()
    if not s:
        raise PriceError(f"Enter the {name}.")
    invalid = PriceError(f"The {name} is not a valid number. Use for example 1500, 1500.50 or 1 500,50.")
    if len(s) > _MAX_TEXT or not re.fullmatch(r"[0-9., ]+", s):
        raise invalid
    whole, decimals = s, ""
    separators = [c for c in s if c in ".,"]
    if len(set(separators)) == 2 or len(separators) == 1:
        if separators.count(separators[-1]) != 1:
            raise invalid
        whole, decimals = s.rsplit(separators[-1], 1)
        if len(separators) == 1 and re.fullmatch(r"[1-9][0-9]{0,2}", whole) and re.fullmatch(r"[0-9]{3}", decimals):
            raise PriceError(f'The {name} "{s}" is ambiguous: thousands or decimals? '
                             f"Write {whole}{decimals} or {whole}{separators[0]}{decimals[:2]}.")
        if not _PLAIN.fullmatch(decimals):
            raise invalid
    if not (_PLAIN.fullmatch(whole) or _GROUPED.fullmatch(whole)):
        raise invalid
    if len(decimals) > 2:
        raise PriceError(f"Enter the {name} with at most 2 decimals.")
    return Decimal(re.sub("[ .,]", "", whole) + "." + (decimals or "0"))


def check_currency(currency: str) -> str:
    if currency not in CURRENCIES:
        raise PriceError("The currency must be EUR or USD.")
    return currency


def _price(currency: str, text: str) -> Decimal:
    value = parse_number(text, "BTC price")
    if not MIN_PRICE <= value <= MAX_PRICE:
        raise PriceError(f"The BTC price must be between {MIN_PRICE:,} and {MAX_PRICE:,} {currency}.")
    return value


# --- conversion ---------------------------------------------------------------

def to_sats(amount: Decimal, price: Decimal) -> int:
    exact = _EXACT.divide(amount * SATS_PER_BTC, price)
    return int(exact.quantize(Decimal(1), context=_EXACT))


def to_fiat(sats: int, price: Decimal) -> Decimal:
    return _EXACT.divide(sats * price, Decimal(SATS_PER_BTC)).quantize(_CENT, context=_EXACT)


# --- stored price -------------------------------------------------------------

def setting_key(currency: str) -> str:
    return f"btc_price_{currency.lower()}"


def price_from(currency: str, price: str, entered_at: str) -> Price:
    """A :class:`Price` from its :meth:`Price.view` fields; PriceError if invalid."""
    value = _price(check_currency(currency), price)
    try:
        entered = datetime.fromisoformat(entered_at)
        if entered.tzinfo is None:
            raise ValueError
        entered = entered.astimezone(timezone.utc).replace(microsecond=0)
    except (ValueError, OverflowError):
        raise PriceError("The time of the BTC price is invalid.") from None
    return Price(currency, value, entered)


async def read(db, currency: str) -> Price | None:
    """The stored price; ``None`` if there is none (or no usable one)."""
    raw = await db.get_setting(setting_key(check_currency(currency)))
    if raw is None:
        return None
    try:
        stored = json.loads(raw)
        return price_from(currency, stored["price"], stored["entered_at"])
    except (ValueError, KeyError, TypeError, PriceError):
        return None


async def save(db, currency: str, text: str, now: datetime | None = None) -> Price:
    """Store the price the user entered; the time is the time of entering it,
    also when the price itself is the same as before."""
    price = Price(currency, _price(check_currency(currency), text),
                  (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0))
    view = price.view()
    await db.set_setting(setting_key(currency), json.dumps({k: view[k] for k in ("price", "entered_at")}))
    return price


async def overview(db, now: datetime | None = None) -> dict:
    """Every currency with its price and age, ``None`` where none is stored."""
    now = now or datetime.now(timezone.utc)
    prices = {}
    for currency in CURRENCIES:
        price = await read(db, currency)
        prices[currency] = price and dict(
            price.view(), age_seconds=max(0, int((now - price.entered_at).total_seconds())))
    return {"prices": prices, "check_after_seconds": int(CHECK_AFTER.total_seconds())}


async def convert(db, currency: str, amount: str) -> dict:
    """Whole sats for a fiat amount at the stored price."""
    price = await read(db, currency)
    if price is None:
        raise PriceError(f"Enter the BTC price in {currency} first.")
    value = parse_number(amount, "amount")
    if not value:
        raise PriceError("The amount must be greater than 0.")
    sats = to_sats(value, price.price)
    if not 1 <= sats <= MAX_SATS:
        raise PriceError("The amount must be between 1 sat and 21,000,000 BTC at this price.")
    return {"amount": plain(value), "amount_sats": sats, "btc_price": price.view()}
