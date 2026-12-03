"""Independent scan membership; blockchain facts stay in the canonical cache.

Only scanners write membership. Acquisition/trace mutations never call here.
No watch key or descriptor is persisted. The only unused addresses kept are the
finite address reserve of a discovery (FEAT-ADDR-1, ``address_reserve``): they
are checked by the recheck but are no scan definitions, scopes or holdings until
the recheck sees an output on them.

``population_keys`` and ``metadata`` are the pure read side of the same
tables; reporting imports them from here so it never depends on the
scanner-facing ``backend.inventory`` module.
"""
import json
from datetime import datetime, timezone

import aiosqlite

from backend.reporting.read_data import rows

# Scan definitions: Registry entries with key access only (REG-1). An entry
# without key access stays ownership evidence but is never scanned or held.
SCAN_DEFINITIONS = ("SELECT address, wallet_name FROM known_addresses "
                    "WHERE key_access = 1 ORDER BY address")
# Reserve addresses the recheck checks besides the scan definitions
# (FEAT-ADDR-1). A reserve address that is already a registry entry is checked
# as that entry, never twice.
RESERVE_DEFINITIONS = ("SELECT r.address, r.discovery_id, r.wallet_name, r.branch_index, r.address_index, "
                       "r.derivation_path FROM address_reserve r WHERE r.status = 'RESERVED' "
                       "AND NOT EXISTS (SELECT 1 FROM known_addresses k WHERE k.address = r.address) "
                       "ORDER BY r.address")
# Scope of an address seen only by a height-range scan: its outputs count, but
# the scope is no complete scan and requires a refresh (FIX-IMPORT-2).
PARTIAL_RANGE = "PARTIAL_RANGE"


async def population_keys(db, *, limit=100_000):
    scanned = await rows(db, "SELECT i.txid, i.vout FROM wallet_inventory_outputs i "
                         "JOIN wallet_inventory_scopes s ON s.address=i.address "
                         "WHERE s.scan_mode != 'STALE_NODE' AND NOT EXISTS (SELECT 1 FROM known_addresses k "
                         "WHERE k.address=i.address AND k.key_access = 0)", limit=limit)
    return {(r["txid"], r["vout"]) for r in scanned}


async def metadata(db):
    scopes = await rows(db, "SELECT * FROM wallet_inventory_scopes ORDER BY address")
    definitions = await rows(db, SCAN_DEFINITIONS)
    without_key = {r["address"] for r in await rows(db,
        "SELECT address FROM known_addresses WHERE key_access = 0")}
    covered = {s["address"] for s in scopes if s["scan_mode"] not in ("STALE_NODE", PARTIAL_RANGE)} - without_key
    policies = await rows(db, "SELECT d.id, d.wallet_name, d.network, d.script_type, "
        "d.start_height, d.end_height, d.gap_limit, d.branch0_last_index, d.branch1_last_index, p.policy_json "
        "FROM wallet_discoveries d LEFT JOIN wallet_inventory_policy p ON p.discovery_id=d.id")
    for p in policies:
        p["scan_policy"] = json.loads(p.pop("policy_json") or "{}")
    return {"scanned_address_count": len(covered), "configured_address_count": len(definitions),
            "refresh_required": any(d["address"] not in covered for d in definitions),
            "oldest_scan_at": min((s["scanned_at"] for s in scopes), default=None),
            "newest_scan_at": max((s["scanned_at"] for s in scopes), default=None),
            "snapshot_heights": sorted({s["block_height"] for s in scopes}),
            "wallets": sorted({d["wallet_name"] for d in definitions + policies}), "discoveries": policies,
            "scope": "Confirmed receipts on known wallet scripts; mempool spends are checked live. "
                     "New derivation ranges require another wallet discovery. A finite scan does not prove completeness."}


def snapshot_for(snapshot, addresses):
    """The part of a discovery snapshot that concerns ``addresses`` only.

    A repeated import must not rewrite outputs or cached transactions of
    addresses it discards (FIX-IMPORT-1)."""
    outputs = [o for o in snapshot["outputs"] if o["address"] in addresses]
    txids = {o["txid"] for o in outputs}
    return {**snapshot, "outputs": outputs,
            "transactions": [t for t in snapshot["transactions"] if t["txid"] in txids]}


async def store_snapshot(writer, addresses, snapshot):
    """Caller owns an isolated transaction. Replace only completely scanned scopes.

    Only a complete snapshot (``snapshot["complete"]``) replaces an address's
    saved outputs; an output it no longer holds is then not in the UTXO set
    or was never received, so its UNSPENT fact is cleared to UNKNOWN. A
    height-range snapshot cannot see outputs outside its range: it adds the
    unspent outputs it saw and removes nothing (FIX-IMPORT-2).
    """
    now = snapshot.get("observed_at") or datetime.now(timezone.utc).isoformat()
    complete = snapshot.get("complete") is True
    for tx in snapshot["transactions"]:
        cursor = await writer.db.execute("SELECT input_total_sats, fee_sats FROM transactions WHERE txid=?", (tx["txid"],))
        existing = await cursor.fetchone()
        existing = dict(existing) if existing else {}
        await writer.upsert_transaction({**existing, **tx}, commit=False)
    for out in snapshot["outputs"]:
        await writer.upsert_outpoint(out, commit=False)
    unspent = {(o["txid"], o["vout"]) for o in snapshot["outputs"] if o["spend_status"] == "UNSPENT"}
    allowed = set()
    for address in sorted(set(addresses)):
        cursor = await writer.db.execute("SELECT scanned_at FROM wallet_inventory_scopes WHERE address=?", (address,))
        previous = await cursor.fetchone()
        if previous and previous["scanned_at"] > now:
            continue  # A newer refresh won while discovery awaited confirmation.
        allowed.add(address)
        if not complete:
            # Keep an existing scope (its last complete scan or its marker).
            await writer.db.execute("INSERT OR IGNORE INTO wallet_inventory_scopes VALUES (?, ?, ?, ?, ?)",
                                    (address, now, snapshot["height"], snapshot["bestblock"], PARTIAL_RANGE))
            continue
        await writer.db.execute("""INSERT INTO wallet_inventory_scopes
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(address) DO UPDATE SET
            scanned_at=excluded.scanned_at, block_height=excluded.block_height,
            bestblock=excluded.bestblock, scan_mode=excluded.scan_mode""",
            (address, now, snapshot["height"], snapshot["bestblock"], snapshot["mode"]))
        cursor = await writer.db.execute("SELECT txid, vout FROM outpoints WHERE address=? "
            "AND spend_status='UNSPENT' AND block_height IS NOT NULL AND block_height <= ?",
            (address, snapshot["height"]))
        for row in await cursor.fetchall():
            if (row["txid"], row["vout"]) not in unspent:
                await writer.db.execute("UPDATE outpoints SET spend_status='UNKNOWN' WHERE txid=? AND vout=?",
                                        (row["txid"], row["vout"]))
        await writer.db.execute("DELETE FROM wallet_inventory_outputs WHERE address=?", (address,))
    for out in snapshot["outputs"]:
        if out["address"] in allowed and out["spend_status"] == "UNSPENT":
            await writer.db.execute("INSERT OR REPLACE INTO wallet_inventory_outputs VALUES (?, ?, ?)",
                                    (out["txid"], out["vout"], out["address"]))


async def _use_reserve(writer, reserve, snapshot):
    """Reserve addresses with an output in a complete recheck become used.

    Each is added to the registry with ``XPUB_DISCOVERY`` evidence of its
    discovery (derivation path and index; the key is not needed), so its
    outputs enter the inventory like those of any registry address. A reserve
    address that meanwhile is a registry entry (shared or manually added) is
    only marked used; the entry stays unchanged (FIX-IMPORT-1). Returns the
    new registry addresses."""
    now = snapshot.get("observed_at") or datetime.now(timezone.utc).isoformat()
    seen = {}
    for out in snapshot["outputs"]:
        seen.setdefault(out["address"], []).append(out.get("block_time"))
    cursor = await writer.db.execute(
        "SELECT r.*, d.label AS discovery_label, d.key_type AS discovery_key_type FROM address_reserve r "
        "JOIN wallet_discoveries d ON d.id = r.discovery_id WHERE r.status = 'RESERVED' ORDER BY r.address")
    candidates = [dict(r) for r in await cursor.fetchall()]
    added = []
    by_discovery = {}
    for row in candidates:
        if row["address"] not in seen:
            continue
        await writer.db.execute("UPDATE address_reserve SET status = 'USED', used_at = ? WHERE address = ?",
                                (now, row["address"]))
        column = f"branch{int(row['branch_index'])}_used_index"
        await writer.db.execute(
            f"UPDATE wallet_discoveries SET {column} = MAX(COALESCE({column}, -1), ?) WHERE id = ?",
            (int(row["address_index"]), row["discovery_id"]))
        if await writer.get_known_address(row["address"]) is not None:
            continue
        times = [t for t in seen[row["address"]] if t]
        by_discovery.setdefault((row["discovery_id"], row["wallet_name"]), []).append({
            "address": row["address"], "branch_index": row["branch_index"],
            "address_index": row["address_index"], "derivation_path": row["derivation_path"],
            "key_type": row["discovery_key_type"] or "", "label": row["discovery_label"] or "",
            "first_seen_at": (datetime.fromtimestamp(min(times), tz=timezone.utc).isoformat() if times else None),
        })
    for (discovery_id, wallet_name), items in sorted(by_discovery.items()):
        batch = await writer.create_known_address_batch(
            name=f"discovery-{discovery_id}-reserve", wallet_name=wallet_name, source="XPUB_DISCOVERY",
            address_count=len(items), imported_count=len(items), commit=False)
        await writer.commit_discovery_results(discovery_id, wallet_name, batch["id"], items, commit=False)
        added.extend(i["address"] for i in items)
    await writer.db.execute("UPDATE wallet_discoveries SET reserve_checked_at = ? WHERE reserve_size IS NOT NULL",
                            (now,))
    return added


async def save_refresh(db, definitions, snapshot, reserve=()):
    from backend.persistence.database import Database, DiscoveryRegistryChanged
    writer = Database(db.path)
    writer.db = await aiosqlite.connect(db.path)
    writer.db.row_factory = aiosqlite.Row
    try:
        await writer.db.execute("PRAGMA foreign_keys=ON")
        await writer.db.execute("PRAGMA busy_timeout=5000")
        await writer.db.execute("BEGIN IMMEDIATE")
        cursor = await writer.db.execute(SCAN_DEFINITIONS)
        if [dict(r) for r in await cursor.fetchall()] != definitions:
            raise DiscoveryRegistryChanged()
        cursor = await writer.db.execute(RESERVE_DEFINITIONS)
        if [dict(r) for r in await cursor.fetchall()] != list(reserve):
            raise DiscoveryRegistryChanged()
        added = await _use_reserve(writer, reserve, snapshot)
        await store_snapshot(writer, [d["address"] for d in definitions] + added,
                             snapshot_for(snapshot, {d["address"] for d in definitions} | set(added)))
        await writer.db.commit()
    except BaseException:
        await writer.db.rollback()
        raise
    finally:
        await writer.close()
