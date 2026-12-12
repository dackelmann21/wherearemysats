"""Complete reuse check on the own node or a local Electrs (FEAT-REUSE-1 point 4).

Counts, per address, the *confirmed* transactions with an output of value to
it up to the current tip:

* primary: one Bitcoin Core ``scanblocks`` over the basic block filter index
  for all addresses of the run (``addr()`` descriptors), then ``getblock`` of
  each relevant block; filter false positives drop out because only real
  outputs are counted;
* fallback, only when Core lacks the capability (no block filter index): a
  locally configured Electrs (``blockchain.scripthash.get_history``).

No external service. Without both sources the check fails with a message that
names the missing index; the lower bound from data in WAMS stays.

The result is stored in ``address_reuse_checks`` (derived data; a new check
replaces the row). The bulk run over all own addresses is a background job
with progress and activity log entries (``REUSE_CHECK_RUN``).
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from backend import activity_log as activity
from backend import run_gate
from backend.address_discovery import is_core_capability_error
from backend.discovery.scan_coordinator import ScanBusy, coordinator_for
from backend.registry.address_validation import address_to_script
from backend.reuse import model
from backend.rpc.bitcoin import NODE_UNREACHABLE_MESSAGE, NodeUnreachableError, RpcError, RpcTimeoutError, sats

SOURCE_CORE = "bitcoin_core_scanblocks"
SOURCE_ELECTRS = "electrs"

MISSING_INDEX = ("Bitcoin Core has no block filter index (blockfilterindex=basic) and no local Electrs "
                 "is configured (ELECTRS_URL). Only the lower bound known in WAMS is shown.")
SCAN_BUSY = "A scan is already running in WAMS or Bitcoin Core. Wait for it to finish and retry."

_DESCRIPTORS_PER_SCAN = 1000

UPSERT = ("INSERT INTO address_reuse_checks (address, receive_tx_count, checked_height, checked_block_hash,"
          " checked_at, source) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(address) DO UPDATE SET"
          " receive_tx_count = excluded.receive_tx_count, checked_height = excluded.checked_height,"
          " checked_block_hash = excluded.checked_block_hash, checked_at = excluded.checked_at,"
          " source = excluded.source")


class ReuseCheckUnavailable(Exception):
    """The check cannot run; the message is safe to show (no addresses)."""


class _NoBlockFilter(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def failure_message(exc: BaseException) -> str:
    if isinstance(exc, ReuseCheckUnavailable):
        return str(exc)
    if isinstance(exc, NodeUnreachableError):
        return NODE_UNREACHABLE_MESSAGE
    if isinstance(exc, ScanBusy):
        return SCAN_BUSY
    if isinstance(exc, (RpcTimeoutError, TimeoutError)):
        return "Bitcoin Core did not answer in time. Bitcoin Core may still be scanning; retry later."
    return "The address reuse check failed. Only the lower bound known in WAMS is shown."


def _address_of(vout: dict) -> Optional[str]:
    spk = vout.get("scriptPubKey") or {}
    return spk.get("address") or (spk.get("addresses") or [None])[0]


async def _scanblocks(rpc, addresses: list[str], tip: int, progress: Callable) -> dict[str, set]:
    by_key = {a.lower(): a for a in addresses}
    found: dict[str, set] = {a: set() for a in addresses}
    for start in range(0, len(addresses), _DESCRIPTORS_PER_SCAN):
        part = addresses[start:start + _DESCRIPTORS_PER_SCAN]
        progress(phase="Scanning block filters", done=start, total=len(addresses))
        try:
            result = await coordinator_for(rpc).run(lambda: rpc.scanblocks(
                ["addr(" + a + ")" for a in part], 0, tip, "basic"))
        except ScanBusy:
            raise
        except RpcError as exc:
            if is_core_capability_error(exc):
                raise _NoBlockFilter() from exc
            raise
        if not isinstance(result, dict) or result.get("completed") is not True:
            raise ReuseCheckUnavailable("Bitcoin Core did not complete the block filter scan. Retry the check.")
        blocks = list(result.get("relevant_blocks") or [])
        for i, blockhash in enumerate(blocks):
            progress(phase="Reading blocks", done=i, total=len(blocks))
            block = await rpc.get_block(blockhash, verbosity=2)
            height = block.get("height")
            if height is None or height > tip:
                continue
            for tx in block.get("tx", []):
                for vout in tx.get("vout", []):
                    key = (_address_of(vout) or "").lower()
                    if key in by_key and (sats(vout.get("value")) or 0) > 0:
                        found[by_key[key]].add(tx.get("txid"))
    return found


async def _electrs(electrs, addresses: list[str], tip: int, progress: Callable) -> dict[str, set]:
    found: dict[str, set] = {}
    for i, address in enumerate(addresses):
        progress(phase="Reading Electrs history", done=i, total=len(addresses))
        script = address_to_script(address)
        if not script:
            raise ReuseCheckUnavailable("An address could not be converted to an output script.")
        scripthash = hashlib.sha256(bytes.fromhex(script)).digest()[::-1].hex()
        txids = set()
        for entry in await electrs.scripthash_history(scripthash):
            height = entry.get("height")
            txid = entry.get("tx_hash")
            if not txid or height is None or height <= 0 or height > tip:
                continue  # unconfirmed or newer than the checked tip
            tx = await electrs.verbose_transaction(txid)
            if any((_address_of(v) or "").lower() == address.lower() and (sats(v.get("value")) or 0) > 0
                   for v in tx.get("vout", [])):
                txids.add(txid)
        found[address] = txids
    return found


async def receiving_counts(rpc, electrs, addresses: Iterable[str],
                           progress: Optional[Callable] = None) -> dict:
    """``{"counts": {address: n}, "height", "block_hash", "source"}``."""
    progress = progress or (lambda **_: None)
    wanted = sorted({a for a in addresses if a})
    tip = await rpc.get_block_count()
    tip_hash = await rpc.get_block_hash(tip)
    try:
        found = await _scanblocks(rpc, wanted, tip, progress)
        source = SOURCE_CORE
    except _NoBlockFilter:
        if electrs is None or not getattr(electrs, "enabled", False):
            raise ReuseCheckUnavailable(MISSING_INDEX) from None
        found = await _electrs(electrs, wanted, tip, progress)
        source = SOURCE_ELECTRS
    return {"counts": {a: len(found.get(a, ())) for a in wanted}, "height": tip,
            "block_hash": tip_hash, "source": source}


async def store(db, result: dict, checked_at: Optional[str] = None) -> None:
    """Write the results without committing (inside the caller's transaction)."""
    checked_at = checked_at or _now()
    for address, count in result["counts"].items():
        await db.db.execute(UPSERT, (address, count, result["height"], result["block_hash"],
                                     checked_at, result["source"]))


async def check_address(db, rpc, electrs, address: str) -> dict:
    """Single check (button in the address view), logged as REUSE_CHECK_ADDRESS
    in the same transaction as the stored result: old -> new status."""
    before = (await model.statuses(db, [address]))[address]
    result = await receiving_counts(rpc, electrs, [address])
    count = result["counts"][address]
    after = model.status(address, before["local_count"], {
        "receive_tx_count": count, "checked_height": result["height"], "checked_at": _now(),
        "source": result["source"]})
    entry = activity.Entry(
        activity.USER, "REUSE_CHECK_ADDRESS",
        f"Address reuse check of {address}: {count} receiving transaction(s) at block {result['height']}"
        + (" (reused)" if after["status"] in model.REUSED else ""),
        "ADDRESS", address,
        {"status": before["status"], "count": before["count"]},
        {"status": after["status"], "count": after["count"], "checked_height": result["height"],
         "source": result["source"]})
    async with db.write_transaction() as tx:
        await store(tx, result, after["checked_at"])
        await activity.insert(tx.db, entry)
    return (await model.statuses(db, [address]))[address]


OWN_ADDRESSES = "SELECT address FROM known_addresses ORDER BY address"


class ReuseCheckRunner:
    """The bulk check of all own addresses: one background run at a time."""

    def __init__(self, db, rpc, electrs=None):
        self.db, self.rpc, self.electrs = db, rpc, electrs
        self.task: Optional[asyncio.Task] = None
        self.state = "IDLE"
        self.message = "No reuse check running."
        self.progress: dict = {}
        self.result: Optional[dict] = None
        self.started_at = self.finished_at = None

    def status(self) -> dict:
        return {"state": self.state, "message": self.message, "progress": dict(self.progress),
                "result": self.result, "started_at": self.started_at, "finished_at": self.finished_at}

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self) -> dict:
        if self.running() or coordinator_for(self.rpc).busy:
            raise ReuseCheckUnavailable(SCAN_BUSY)
        # FEAT-LOG-2b: not while the activity log is cleared (ClearInProgress, 409).
        self.task = run_gate.task(run_gate.REUSE_CHECK, self._run)
        self.state, self.message = "RUNNING", "Checking own addresses on the node."
        self.progress, self.result = {}, None
        self.started_at, self.finished_at = _now(), None
        return self.status()

    def _progress(self, **fields) -> None:
        self.progress.update(fields)

    async def _run(self) -> None:
        addresses: list[str] = []
        ok = False
        details = None
        try:
            cursor = await self.db.db.execute(OWN_ADDRESSES)
            addresses = [r[0] for r in await cursor.fetchall()]
            await activity.job_started(self.db, "REUSE_CHECK_RUN",
                                       f"Address reuse check of {len(addresses)} own addresses started",
                                       details={"addresses": len(addresses)})
            async with coordinator_for(self.rpc).reserve():
                result = await receiving_counts(self.rpc, self.electrs, addresses, self._progress)
            async with self.db.write_transaction() as tx:
                await store(tx, result)
            statuses = await model.statuses(self.db, addresses)
            reused = sum(1 for s in statuses.values() if s["status"] in model.REUSED)
            self.result = {"checked": len(addresses), "reused": reused, "height": result["height"],
                           "source": result["source"]}
            self.message = (f"{len(addresses)} own addresses checked, {reused} reused, "
                            f"block {result['height']}")
            self.state, ok, details = "COMPLETE", True, dict(self.result)
        except asyncio.CancelledError:
            self.state, self.message = "FAILED", "Reuse check interrupted; previous results kept."
        except Exception as exc:  # noqa: BLE001 - terminal state with a safe message
            self.state, self.message = "FAILED", failure_message(exc)
        finally:
            self.finished_at = _now()
            await activity.job_finished(self.db, "REUSE_CHECK_RUN",
                                        self.message if ok else "Address reuse check failed: " + self.message,
                                        ok, details=details)

    async def close(self) -> None:
        if self.running():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
