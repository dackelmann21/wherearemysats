"""Reuse status per address (FEAT-REUSE-1 points 3 and 4).

Two values, always kept apart:

* the **local count**: distinct transactions stored in WAMS with an output of
  value to the address - a lower bound ("at least N, known in WAMS"). Several
  outputs in one transaction count once; a transaction known from several
  traces is stored once; outputs without address (OP_RETURN, non-standard)
  or without value are ignored;
* the **verified count** of the last complete check on the own node or a local
  Electrs (``address_reuse_checks``): "N, verified on-chain, block X".

When the local count exceeds the verified one (new transactions since the
check), the local count applies and the check is marked outdated.

Read-only derivation: nothing here writes, and no evaluator, ownership,
inventory or report code reads it.
"""
from __future__ import annotations

from typing import Iterable, Optional

REUSED_KNOWN = "REUSED_KNOWN"
REUSED_VERIFIED = "REUSED_VERIFIED"
SINGLE_USE_VERIFIED = "SINGLE_USE_VERIFIED"
UNCHECKED = "UNCHECKED"
STATUSES = (REUSED_KNOWN, REUSED_VERIFIED, SINGLE_USE_VERIFIED, UNCHECKED)
REUSED = (REUSED_KNOWN, REUSED_VERIFIED)

_CHUNK = 500

LOCAL_ALL = ("SELECT address, COUNT(DISTINCT txid) AS n FROM outpoints INDEXED BY idx_outpoints_address_txid"
             " WHERE address IS NOT NULL AND amount_sats > 0 GROUP BY address")


async def _fetch(db, sql, params=()):
    cursor = await db.db.execute(sql, params)
    return await cursor.fetchall()


def _chunks(values: list, size: int = _CHUNK):
    for i in range(0, len(values), size):
        yield values[i:i + size]


async def local_counts(db, addresses: Optional[Iterable[str]] = None, minimum: int = 1) -> dict[str, int]:
    """Distinct receiving transactions per address in WAMS (lower bound)."""
    if addresses is None:
        rows = await _fetch(db, LOCAL_ALL)
        return {r["address"]: int(r["n"]) for r in rows if int(r["n"]) >= minimum}
    wanted = sorted({a for a in addresses if a})
    result: dict[str, int] = {}
    for part in _chunks(wanted):
        marks = ",".join("?" * len(part))
        rows = await _fetch(
            db, "SELECT address, COUNT(DISTINCT txid) AS n FROM outpoints INDEXED BY idx_outpoints_address_txid"
                f" WHERE address IN ({marks}) AND amount_sats > 0 GROUP BY address", part)
        result.update({r["address"]: int(r["n"]) for r in rows if int(r["n"]) >= minimum})
    return result


async def checks(db, addresses: Optional[Iterable[str]] = None) -> dict[str, dict]:
    if addresses is None:
        return {r["address"]: dict(r) for r in await _fetch(db, "SELECT * FROM address_reuse_checks")}
    wanted = sorted({a for a in addresses if a})
    result: dict[str, dict] = {}
    for part in _chunks(wanted):
        marks = ",".join("?" * len(part))
        rows = await _fetch(db, f"SELECT * FROM address_reuse_checks WHERE address IN ({marks})", part)
        result.update({r["address"]: dict(r) for r in rows})
    return result


def status(address: str, local: int, check: Optional[dict]) -> dict:
    """The displayed status of one address from both values."""
    local = int(local or 0)
    out = {"address": address, "status": UNCHECKED, "count": local, "local_count": local,
           "verified_count": None, "checked_height": None, "checked_at": None, "source": None,
           "outdated": False}
    if check is not None:
        verified = int(check["receive_tx_count"])
        out.update(verified_count=verified, checked_height=check["checked_height"],
                   checked_at=check["checked_at"], source=check["source"])
        if local > verified:
            out["outdated"] = True
        else:
            out["count"] = verified
            out["status"] = REUSED_VERIFIED if verified >= 2 else SINGLE_USE_VERIFIED
            return out
    if local >= 2:
        out["status"] = REUSED_KNOWN
    return out


async def statuses(db, addresses: Iterable[str]) -> dict[str, dict]:
    """Status of every given address (UNCHECKED when nothing is known)."""
    wanted = sorted({a for a in addresses if a})
    counts = await local_counts(db, wanted)
    found = await checks(db, wanted)
    return {a: status(a, counts.get(a, 0), found.get(a)) for a in wanted}


async def annotations(db, addresses: Iterable[str]) -> dict[str, dict]:
    """Only the addresses with something to show (reused, or checked): the
    sidecar map added to existing API responses."""
    return {a: s for a, s in (await statuses(db, addresses)).items()
            if s["status"] != UNCHECKED or s["verified_count"] is not None}
