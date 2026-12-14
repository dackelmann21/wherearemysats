"""Write endpoints and background runs -> activity log actions (FEAT-LOG-1 point 2).

``ROUTE_ACTIONS`` lists every registered write route (POST / PUT / PATCH /
DELETE) that writes an activity entry, with its action codes. ``EXCEPTIONS``
lists the write routes that do not, each with the reason. The completeness
test (``tests/integration/test_activity_log_completeness.py``) fails for a
route that is in neither, so a future write route without a log entry shows
up in the test. ``docs/ACTIVITY_LOG.md`` carries the same table.

Category ``USER`` actions are user data changes, written in the same database
transaction as the change. Category ``JOB`` actions are background runs with
an entry at start and one at the end.
"""

ROUTE_ACTIONS: dict[str, tuple[str, ...]] = {
    # Acquisitions, Disposals, Exchange Exits
    "POST /api/acquisitions": ("ACQUISITION_CREATED",),
    "PATCH /api/acquisitions/{acq_id}": ("ACQUISITION_UPDATED",),
    "DELETE /api/acquisitions/{acq_id}": ("ACQUISITION_DELETED",),
    "DELETE /api/acquisitions": ("ACQUISITIONS_DELETED_ALL", "ACQUISITION_DELETED"),
    "POST /api/acquisitions/import": ("ACQUISITION_IMPORT", "ACQUISITION_CREATED", "ACQUISITION_UPDATED"),
    "POST /api/acquisitions/{acq_id}/retrace": ("ACQUISITION_RETRACED",),
    "POST /api/disposals": ("DISPOSAL_CREATED",),
    "PATCH /api/disposals/{disposal_id}": ("DISPOSAL_UPDATED",),
    "DELETE /api/disposals/{disposal_id}": ("DISPOSAL_DELETED",),
    "POST /api/exchange-exits": ("EXIT_CONFIRMED",),
    "PATCH /api/exchange-exits/{exit_id}": ("EXIT_UPDATED",),
    "DELETE /api/exchange-exits/{exit_id}": ("EXIT_DELETED",),
    # Exit marks
    "POST /api/exit-marks": ("EXIT_MARK_SET",),
    "POST /api/exit-marks/unmark": ("EXIT_MARK_REMOVED",),
    "POST /api/exit-marks/no-exit": ("EXIT_MARK_NO_EXIT",),
    "POST /api/exit-marks/spending": ("EXIT_MARK_SPENDING_SET",),
    # Traces, ownership, custody
    "POST /api/traces": ("TRACE_CREATED", "ANALYSIS_JOB_RUN"),
    "DELETE /api/traces": ("TRACES_DELETED_ALL", "TRACE_DELETED"),
    "DELETE /api/traces/{trace_id}": ("TRACE_DELETED",),
    "POST /api/traces/rerun-all": ("TRACES_RERUN_ALL_RUN",),
    "POST /api/traces/{trace_id}/continue": ("TRACE_RECHECK_RUN", "ANALYSIS_JOB_RUN"),
    "POST /api/traces/{trace_id}/follow": ("ANALYSIS_JOB_RUN",),
    "POST /api/traces/{trace_id}/select": ("OWNERSHIP_SET",),
    "POST /api/traces/{trace_id}/outpoints/{txid}/{vout}/classify": (
        "OWNERSHIP_SET", "ADDRESS_CONFIRMED", "ADDRESS_DELETED", "ADDRESS_KEY_ACCESS_CHANGED"),
    "POST /api/outpoints/{txid}/{vout}/classify": (
        "OWNERSHIP_SET", "ADDRESS_CONFIRMED", "ADDRESS_DELETED", "ADDRESS_KEY_ACCESS_CHANGED"),
    "POST /api/traces/{trace_id}/custodial-boundaries": ("CUSTODY_BOUNDARY_SET",),
    "DELETE /api/traces/{trace_id}/custodial-boundaries/{boundary_id}": ("CUSTODY_BOUNDARY_REMOVED",),
    "DELETE /api/traces/{trace_id}/outpoints/{txid}/{vout}/custody": ("CUSTODY_BOUNDARY_REMOVED",),
    "POST /api/traces/{trace_id}/custodial-suggestions/{txid}/{vout}/decline": ("CUSTODY_SUGGESTION_DECLINED",),
    "DELETE /api/traces/{trace_id}/custodial-suggestions/{txid}/{vout}/decline": ("CUSTODY_SUGGESTION_RESET",),
    "POST /api/traces/{trace_id}/custody-bridges": ("CUSTODY_BRIDGE_CONFIRMED",),
    "DELETE /api/traces/{trace_id}/custody-bridges/{bridge_id}": ("CUSTODY_BRIDGE_REMOVED",),
    "POST /api/traces/{trace_id}/ownership-custody-conflicts/{conflict_id}/resolve": ("CUSTODY_CONFLICT_RESOLVED",),
    "POST /api/annotations": ("ANNOTATION_ADDED",),
    # Known addresses, evidence, wallet discovery
    "POST /api/registry/import": ("ADDRESS_IMPORT", "ADDRESS_ADDED"),
    "PATCH /api/registry/addresses/{address:path}": ("ADDRESS_KEY_ACCESS_CHANGED",),
    "DELETE /api/registry/addresses/{address:path}": ("ADDRESS_DELETED",),
    "DELETE /api/registry/addresses": ("ADDRESSES_DELETED_ALL", "ADDRESS_DELETED"),
    "DELETE /api/registry/batches/{batch_id}": ("ADDRESS_BATCH_DELETED", "ADDRESS_DELETED"),
    "POST /api/registry/addresses/{address:path}/confirm": ("ADDRESS_CONFIRMED",),
    "POST /api/registry/conflicts/{conflict_id}/resolve": ("ADDRESS_CONFLICT_RESOLVED",),
    "DELETE /api/registry/evidence/{address}/{source}": ("EVIDENCE_DELETED",),
    "DELETE /api/discovery/{discovery_id}": ("DISCOVERY_DELETED", "ADDRESS_DELETED"),
    "POST /api/discovery/sessions": ("WALLET_DISCOVERY_RUN",),
    "POST /api/discovery/sessions/{handle}/commit": ("DISCOVERY_IMPORTED", "ADDRESS_ADDED"),
    # Inventory, reverse address scan
    "POST /api/inventory/refresh": ("INVENTORY_RECHECK_RUN",),
    "POST /api/reverse/address/scan": ("ADDRESS_SCAN_RUN",),
    # Origins and No-Acquisition anchors
    "PUT /api/provenance/origins/{txid}/{vout}/resolution": ("ORIGIN_RESOLUTION_SET",),
    "DELETE /api/provenance/origins/{txid}/{vout}/resolution": ("ORIGIN_RESOLUTION_REMOVED",),
    "POST /api/provenance/origins/{txid}/{vout}/entry-resolution": (
        "ORIGIN_ENTRY_RESOLVED", "OWNERSHIP_SET", "ORIGIN_RESOLUTION_SET", "ORIGIN_RESOLUTION_REMOVED"),
    "PATCH /api/provenance/anchors/{txid}/{vout}": ("ANCHOR_NOTE_UPDATED",),
    # Settings
    "PUT /api/node-settings": ("NODE_SETTINGS_SAVED",),
    "PUT /api/btc-price": ("BTC_PRICE_SET",),
    # Address reuse (FEAT-REUSE-1)
    "POST /api/addresses/reuse/check": ("REUSE_CHECK_ADDRESS",),
    "POST /api/addresses/reuse/check-own": ("REUSE_CHECK_RUN",),
    # Activity log itself (FEAT-LOG-2): the user clears it, one entry remains
    "POST /api/activity/clear": ("ACTIVITY_LOG_CLEARED",),
}

EXCEPTIONS: dict[str, str] = {
    "POST /api/acquisitions/import/preview":
        "Read-only CSV preview: no Acquisition, trace or evidence is written.",
    "POST /api/acquisitions/{acquisition_id}/exchange-exit-candidates":
        "Read-only candidate list for the Exit editor (POST only because of the request body).",
    "POST /api/analyze":
        "Read-only lookup of a transaction; caches blockchain facts only, no user data.",
    "POST /api/btc-price/convert":
        "Read-only conversion of a fiat amount at the stored price (POST only because of the request body).",
    "POST /api/discovery/plan":
        "Read-only derivation plan; the key is used in memory only.",
    "POST /api/discovery/preview":
        "Read-only derivation preview; the key is used in memory only.",
    "POST /api/discovery/run":
        "Removed endpoint: always answers 410 Gone, writes nothing.",
    "DELETE /api/discovery/sessions/{handle}":
        "Discards an in-memory review; a scan still running writes its own end entry "
        "(WALLET_DISCOVERY_RUN, cancelled).",
    "POST /api/exit-planner/selection":
        "Read-only sum and class of selected UTXOs (POST only because of the request body).",
    "POST /api/exit-planner/suggest":
        "Read-only UTXO proposal for an amount (POST only because of the request body).",
    "POST /api/exports":
        "Read-only export job in memory (temporary file); exports are not data changes.",
    "DELETE /api/exports/{handle}":
        "Cancels an in-memory export job; nothing in the database changes.",
    "POST /api/node-settings/test":
        "Read-only connection probe; nothing is saved.",
    "POST /api/reverse/address/scan/{job_id}/abort":
        "Requests the abort of a running scan; the scan job writes its own end entry "
        "(ADDRESS_SCAN_RUN, cancelled).",
}

# Background runs and where they write their start / end entries.
JOB_ACTIONS: dict[str, str] = {
    "WALLET_DISCOVERY_RUN": "Wallet discovery scan (xpub/descriptor, key never logged).",
    "INVENTORY_RECHECK_RUN": "Recheck of saved and reserve addresses, incl. exit-mark spend check.",
    "TRACES_RERUN_ALL_RUN": "Re-run of all saved traces.",
    "TRACE_RECHECK_RUN": "Synchronous re-check of a Forward Provenance trace.",
    "ANALYSIS_JOB_RUN": "Analysis / reverse walk on the background worker (create, re-check, follow).",
    "ADDRESS_SCAN_RUN": "Reverse address discovery scan (scanblocks / Electrs).",
    "REUSE_CHECK_RUN": "Address reuse check of all own addresses on the node (FEAT-REUSE-1).",
}
