"""Activity log watches per domain object (FEAT-LOG-1 point 4).

Each function registers one :class:`backend.activity_log.Watch` on the rows a
user action is about to change. Only fields worth showing as "old -> new" are
selected; free-text fields (notes, comments, labels) are redacted by the
helper. No xpub, descriptor or credential is ever selected.
"""

from __future__ import annotations

from typing import Iterable, Optional

from backend.activity_log import Scope, display_ref

OUTPOINT = "{t}.txid || ':' || {t}.vout"


async def max_id(db, table: str) -> int:
    cursor = await db.db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}")
    return int((await cursor.fetchone())[0])


def _in(values: Iterable) -> tuple[str, tuple]:
    values = tuple(values)
    return ",".join("?" * len(values)) or "NULL", values


def _outpoints_clause(outpoints, txid_col="txid", vout_col="vout"):
    keys = sorted({(str(t), int(v)) for t, v in outpoints})
    if not keys:
        return "0", ()
    clause = " OR ".join(f"({txid_col} = ? AND {vout_col} = ?)" for _ in keys)
    return "(" + clause + ")", tuple(x for k in keys for x in k)


# -- Acquisitions, Disposals, Exits -----------------------------------------

_ACQ = ("SELECT id AS ref, acquisition_date, source, reference, notes,"
        " origin_txid || ':' || origin_vout AS outpoint FROM acquisitions WHERE ")


async def acquisitions(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(db, action, "ACQUISITION", _ACQ + where, params, label="Acquisition")


async def acquisition_status(scope: Scope, db, acq_id: int):
    return await scope.watch(
        db, "ACQUISITION_RETRACED", "ACQUISITION",
        "SELECT id AS ref, status, trace_status, trace_id FROM acquisitions WHERE id = ?", (acq_id,),
        summarize=lambda kind, ref, old, new: (
            f"Acquisition #{ref} retraced: status {(old or {}).get('status', '–')} → "
            f"{(new or {}).get('status', (old or {}).get('status', '–'))}"))


_DISPOSAL = ("SELECT id AS ref, disposal_type, disposal_date, btc_amount, gross_proceeds_eur,"
             " fees_eur, net_proceeds_eur, broker AS source, reference, notes,"
             " (SELECT group_concat(acquisition_id || ':' || allocated_sats, ',') FROM"
             "  (SELECT acquisition_id, allocated_sats FROM disposal_acquisition_links l"
             "   WHERE l.disposal_id = disposals.id ORDER BY acquisition_id)) AS allocations"
             " FROM disposals WHERE ")


async def disposals(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(db, action, "DISPOSAL", _DISPOSAL + where, params, label="Disposal")


_EXIT = ("SELECT id AS ref, txid, exit_date, broker AS exchange, reference, notes, disposal_id,"
         " (SELECT COUNT(*) FROM exchange_exit_sources s WHERE s.exchange_exit_id = exchange_exits.id)"
         " AS sources FROM exchange_exits WHERE ")


async def exits(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(db, action, "EXCHANGE_EXIT", _EXIT + where, params, label="Exchange Exit")


async def exit_marks(scope: Scope, db, action: str):
    """All exit marks (a small table): the request names outpoints as text."""
    return await scope.watch(
        db, action, "OUTPOINT",
        "SELECT txid || ':' || vout AS ref, status, spending_txid FROM exit_marks",
        (), label="Exit mark")


# -- Traces, ownership, custody ---------------------------------------------

_TRACE = ("SELECT id AS ref, name, trace_mode,"
          " start_txid || COALESCE(':' || start_vout, '') AS start FROM traces WHERE ")


async def traces(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(db, action, "TRACE", _TRACE + where, params, label="Trace")


def _ownership_summary(kind, ref, old, new):
    before = (old or {}).get("ownership_status") or "UNKNOWN"
    after = (new or {}).get("ownership_status") or "UNKNOWN"
    if before == after:
        return f"Ownership of {ref} updated ({after})"
    return f"Ownership of {ref} set to {after} (was {before})"


async def ownership(scope: Scope, db, outpoints, action: str = "OWNERSHIP_SET", summarize=None):
    """The user's classification only: the re-walk after it is not logged."""
    clause, params = _outpoints_clause(outpoints)
    return await scope.watch(
        db, action, "OUTPOINT",
        "SELECT txid || ':' || vout AS ref, ownership_status, classification_source, wallet_name"
        " FROM ownership WHERE " + clause, params, summarize=summarize or _ownership_summary, once=True)


def custody_removed_summary(kind, ref, old, new):
    return (f"Custodial boundary at {ref} removed (ownership "
            f"{(old or {}).get('ownership_status') or 'UNKNOWN'} → "
            f"{(new or {}).get('ownership_status') or 'UNKNOWN'})")


async def custodial_boundaries(scope: Scope, db, action: str, trace_id: int):
    return await scope.watch(
        db, action, "OUTPOINT",
        "SELECT id AS key, txid || ':' || vout AS ref, trace_id, service_name, note"
        " FROM custodial_boundaries WHERE trace_id = ?", (trace_id,), label="Custodial boundary at")


async def custodial_dismissals(scope: Scope, db, action: str, trace_id: int):
    return await scope.watch(
        db, action, "OUTPOINT",
        "SELECT id AS key, txid || ':' || vout AS ref, trace_id, confidence, service_name, note"
        " FROM custodial_dismissals WHERE trace_id = ?", (trace_id,),
        label="Custody suggestion decline at")


async def custody_bridges(scope: Scope, db, action: str, trace_id: int):
    return await scope.watch(
        db, action, "OUTPOINT",
        "SELECT id AS key, destination_txid || ':' || destination_vout AS ref, trace_id,"
        " service_name, provenance, note FROM custody_bridges WHERE trace_id = ?", (trace_id,),
        label="Custody bridge to")


async def custody_conflicts(scope: Scope, db, conflict_id: int):
    return await scope.watch(
        db, "CUSTODY_CONFLICT_RESOLVED", "OUTPOINT",
        "SELECT id AS key, txid || ':' || vout AS ref, trace_id, status"
        " FROM ownership_custody_conflicts WHERE id = ?", (conflict_id,),
        label="Ownership/custody conflict at")


async def annotations(scope: Scope, db, since_id: int):
    return await scope.watch(
        db, "ANNOTATION_ADDED", "ANNOTATION",
        "SELECT id AS key, entity_id AS ref, entity_type, tag, note FROM annotations WHERE id > ?",
        (since_id,), label="Annotation on")


# -- Known addresses, evidence, discovery -----------------------------------

_ADDRESS = "SELECT address AS ref, wallet_name, label, key_access FROM known_addresses WHERE "


async def known_addresses(scope: Scope, db, action: str, where: str, params=(), label="Known address"):
    return await scope.watch(db, action, "ADDRESS", _ADDRESS + where, params, label=label)


async def evidence(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(
        db, action, "ADDRESS",
        "SELECT id AS key, address AS ref, wallet_name, source FROM address_evidence WHERE " + where,
        params, label="Address evidence for")


async def address_conflicts(scope: Scope, db, conflict_id: int):
    return await scope.watch(
        db, "ADDRESS_CONFLICT_RESOLVED", "ADDRESS",
        "SELECT id AS key, address AS ref, wallet_name, evidence_wallet_name, status"
        " FROM address_conflicts WHERE id = ?", (conflict_id,), label="Address conflict for")


async def discoveries(scope: Scope, db, action: str, where: str, params=()):
    return await scope.watch(
        db, action, "WALLET_DISCOVERY",
        "SELECT id AS ref, wallet_name, script_type, network, status FROM wallet_discoveries WHERE " + where,
        params, label="Wallet discovery")


# -- Origins, No-Acquisition anchors ----------------------------------------

async def origin_resolutions(scope: Scope, conn, action: str, outpoints):
    clause, params = _outpoints_clause(outpoints)
    return await scope.watch(
        conn, action, "OUTPOINT",
        "SELECT txid || ':' || vout AS ref, resolution_type, comment"
        " FROM provenance_origin_resolutions WHERE " + clause, params,
        label="No-Acquisition decision at")


async def anchor_notes(scope: Scope, conn, network: str, outpoints, action="ANCHOR_NOTE_UPDATED"):
    clause, params = _outpoints_clause(outpoints)
    return await scope.watch(
        conn, action, "OUTPOINT",
        "SELECT txid || ':' || vout AS ref, source, note FROM no_acquisition_annotations"
        " WHERE network = ? AND " + clause, (network, *params),
        label="No-Acquisition anchor basis at")


def count_text(count: int, word: str, plural: Optional[str] = None) -> str:
    return f"{count} " + (word if count == 1 else plural or word + "s")


__all__ = ["display_ref"]
