"""Current wallet set, independent of Acquisitions and of trace creation.

Wallet definitions currently come from the canonical address registry/evidence.
The boundary consumes scripts/addresses, not keys: future descriptor providers
can supply the same facts without a second inventory or provenance engine.
Historical per-outpoint ownership is not current wallet membership.
"""
import asyncio
from datetime import datetime, timezone

from backend import activity_log as activity
from backend import run_gate
from backend.discovery.service import WalletDiscovery
from backend.discovery.scan_coordinator import coordinator_for
from backend.persistence.inventory import RESERVE_DEFINITIONS, SCAN_DEFINITIONS, save_refresh
from backend.reporting.read_data import rows
from backend.rpc.bitcoin import NODE_UNREACHABLE_MESSAGE, NodeUnreachableError

INVENTORY_OUTPUTS = "SELECT txid, vout, address FROM wallet_inventory_outputs"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _plural(count, word, plural=None):
    return f"{count} " + (word if count == 1 else plural or word + "s")


XPUB_ADDRESSES = "SELECT DISTINCT address FROM address_evidence WHERE source = 'XPUB_DISCOVERY'"
# Wallets whose discovery has an address reserve (FEAT-ADDR-1).
RESERVE_WALLETS = "SELECT DISTINCT wallet_name FROM wallet_discoveries WHERE reserve_size IS NOT NULL"


def recheck_result(definitions, before, after, started_at, xpub_addresses=frozenset(),
                   reserve_wallets=frozenset(), reserve_checked=0, reserve_used=0):
    """Counts of one recheck (FIX-INV-1): outputs it added / removed.

    ``discover_hints`` (owner decision 2026-11-27): per xpub-discovered wallet
    with new activity on a saved address - a new UTXO, or a UTXO spent since
    the last check (its change usually lands on a new, unsaved address).
    Discovery stored only used addresses, so activity on the last known
    address is no signal by itself.

    FEAT-ADDR-1: a wallet with an address reserve gets no such hint; its
    reserve counter (``backend.persistence.address_reserve``) replaces it.
    ``reserve_checked`` / ``reserve_used``: reserve addresses checked, and
    reserve addresses that had an output and were added to the registry.
    ``checked_addresses`` counts the saved (registry) addresses only; the
    reserve is the separate ``reserve_checked`` count (FIX-UI-11). Counts
    only, never addresses.
    """
    wallet_of = {d["address"]: d["wallet_name"] for d in definitions}
    before = {k: a for k, a in before.items() if a in wallet_of}
    after = {k: a for k, a in after.items() if a in wallet_of}
    new = {k: after[k] for k in after.keys() - before.keys()}
    spent = {k: before[k] for k in before.keys() - after.keys()}
    hints = {}
    for kind, changed in (("new_utxos", new), ("spent_utxos", spent)):
        for address in changed.values():
            if address in xpub_addresses and wallet_of[address] not in reserve_wallets:
                hint = hints.setdefault(wallet_of[address], {"new_utxos": 0, "spent_utxos": 0})
                hint[kind] += 1
    return {"checked_addresses": len(wallet_of), "new_utxos": len(new), "spent_utxos": len(spent),
            "changed": bool(new or spent), "started_at": started_at, "finished_at": _now(),
            "reserve_checked": reserve_checked, "reserve_used": reserve_used,
            "discover_hints": [dict(wallet_name=w, **hints[w]) for w in sorted(hints)]}


def recheck_message(result, has_reserve=False):
    """``has_reserve``: at least one wallet has an address reserve (FIX-UI-11);
    then only addresses beyond the reserve need another discovery."""
    checked = _plural(result["checked_addresses"], "saved address", "saved addresses")
    if result.get("reserve_checked"):  # FIX-UI-11: without a reserve the message stays as before
        checked += " + " + _plural(result["reserve_checked"], "reserve address", "reserve addresses")
    checked += " checked"
    hint = ("Addresses beyond the reserve require wallet discovery." if has_reserve
            else "New addresses require wallet discovery.")
    if not result["changed"]:
        return f"Recheck complete: {checked}, no changes. {hint}"
    return (f"Recheck complete: {checked}, {_plural(result['new_utxos'], 'new UTXO')}, "
            f"{_plural(result['spent_utxos'], 'UTXO')} spent since the last check. {hint}")


class InventoryRefresh:
    """One bounded background refresh, sharing the existing scan reservation."""
    def __init__(self, db, rpc):
        self.db, self.rpc = db, rpc
        self.task = None
        self.generation = 0
        self.restart_required = False
        self.state = "IDLE"
        self.message = "No refresh running. Showing the last saved snapshot; refresh to check for new receipts."
        # Last run (FIX-INV-1): kept until the next start; in memory only.
        self.result = None
        self.started_at = self.finished_at = None

    def status(self):
        return {"state": self.state, "message": self.message, "result": self.result,
                "started_at": self.started_at, "finished_at": self.finished_at}

    def start(self):
        from backend.discovery.wallet_scan import SessionError
        if self.restart_required:
            raise SessionError("Restart WAMS to activate the saved node settings before refreshing inventory.")
        if (self.task and not self.task.done()) or coordinator_for(self.rpc).busy:
            raise SessionError("A WAMS scan is already running. Wait for it to finish.")
        # FEAT-LOG-2b: not while the activity log is cleared (ClearInProgress, 409).
        generation = self.generation
        self.task = run_gate.task(run_gate.INVENTORY_RECHECK, lambda: self._run(generation))
        self.state, self.message = "RUNNING", "Rechecking saved addresses."
        self.result, self.started_at, self.finished_at = None, _now(), None
        return self.status()

    async def _run(self, generation):
        # FEAT-LOG-1: start and end of every recheck (counts only, no addresses).
        await activity.job_started(self.db, "INVENTORY_RECHECK_RUN", "Inventory recheck started")
        try:
            async with asyncio.timeout(7200), coordinator_for(self.rpc).reserve():
                definitions = await rows(self.db, SCAN_DEFINITIONS)
                info = await self.rpc.get_blockchain_info()
                if info.get("initialblockdownload") is not False:
                    raise ValueError("Node is not synced")
                # Registry import is mainnet-only; discovery also records network.
                networks = {d["network"] for d in await self.db.list_wallet_discoveries()}
                if info.get("chain") != "main" and networks != {"testnet"}:
                    raise ValueError("Wallet/node network mismatch")
                # FEAT-ADDR-1: the address reserve is checked in the same scan.
                reserve = await rows(self.db, RESERVE_DEFINITIONS)
                before = {(r["txid"], r["vout"]): r["address"] for r in await rows(self.db, INVENTORY_OUTPUTS)}
                if definitions or reserve:
                    addresses = [d["address"] for d in definitions] + [r["address"] for r in reserve]
                    scanner = WalletDiscovery(self.rpc, self.db)
                    scan = await scanner.scan_current_scripts(addresses)
                    snapshot = await scanner.inventory_snapshot(scan["transactions"],
                        addresses, scan["height"], scan["bestblock"], "scantxoutset",
                        complete=True)
                    if generation != self.generation:
                        raise ValueError("Scan context changed")
                    await save_refresh(self.db, definitions, snapshot, reserve)
                after = {(r["txid"], r["vout"]): r["address"] for r in await rows(self.db, INVENTORY_OUTPUTS)}
                xpub = {r["address"] for r in await rows(self.db, XPUB_ADDRESSES)}
                reserved = {r["wallet_name"] for r in await rows(self.db, RESERVE_WALLETS)}
                used = {r["address"] for r in reserve} - {r["address"] for r in await rows(self.db, RESERVE_DEFINITIONS)}
                self.result = recheck_result(await rows(self.db, SCAN_DEFINITIONS), before, after, self.started_at,
                                             xpub, reserved, len(reserve), len(used))
                self.result["exit_marks"] = await self._check_exit_marks()
                self.state, self.message = "COMPLETE", recheck_message(self.result, bool(reserved))
        except asyncio.CancelledError:
            self.state, self.message = "FAILED", "Refresh interrupted. Previous snapshot retained; Core may still be scanning."
        except NodeUnreachableError:
            self.state, self.message = "FAILED", NODE_UNREACHABLE_MESSAGE + " Previous snapshot retained."
        except Exception:
            # RPC exceptions may contain sensitive addresses or connection data.
            self.state, self.message = "FAILED", "Refresh failed or its context changed. Previous snapshot retained; retry with a synced local node."
        finally:
            self.finished_at = _now()
            await self._log_end()

    async def _log_end(self):
        ok = self.state == "COMPLETE"
        details = None
        if ok and self.result:
            marks = self.result.get("exit_marks") or {}
            details = {k: self.result.get(k) for k in (
                "checked_addresses", "reserve_checked", "new_utxos", "spent_utxos", "reserve_used")}
            if marks.get("state") == "COMPLETE":
                details["exit_marks_newly_spent"] = marks.get("newly_spent")
        await activity.job_finished(self.db, "INVENTORY_RECHECK_RUN", self.message, ok, details=details)

    async def _check_exit_marks(self):
        """FEAT-EXIT-1: after the recheck, find marked UTXOs that were spent.

        A failure here never fails the recheck: its result says so instead.
        A detected spend is a proposal, never an Exit."""
        from backend.acquisitions.exit_marks import detect_spent
        try:
            return dict(await detect_spent(self.db, self.rpc), state="COMPLETE")
        except NodeUnreachableError:
            return {"state": "FAILED", "message": NODE_UNREACHABLE_MESSAGE}
        except Exception:
            return {"state": "FAILED", "message": "Exit marks could not be checked; retry the recheck."}

    async def invalidate(self):
        self.generation += 1
        if self.task and not self.task.done():
            self.task.cancel()
            await self.task

    async def close(self):
        await self.invalidate()
