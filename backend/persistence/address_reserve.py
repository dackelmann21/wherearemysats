"""Address reserve counter (FEAT-ADDR-1), read side only.

Per discovered wallet key (one ``wallet_discoveries`` row with a reserve) and
branch: highest reserved index minus highest used index = free addresses.
Only discoveries with an address reserve have a counter; manually imported
addresses and discoveries made before the reserve existed have none.

Levels per branch, and per wallet the worst of its branches:

* ``OK``        - more than half of the branch reserve is free;
* ``LOW``       - half or more used (stage 1, "xpub refresh recommended");
* ``EXHAUSTED`` - no free address (stage 2, "xpub refresh required").

Levels are derived from the stored rows only, so a message disappears exactly
when a discovery refilled the reserve.
"""

from backend.reporting.read_data import rows

BRANCHES = ((0, "receive"), (1, "change"))
_RANK = {"OK": 0, "LOW": 1, "EXHAUSTED": 2}

_DISCOVERIES = ("SELECT id, wallet_name, label, script_type, account_path, reserve_size, "
                "branch0_used_index, branch1_used_index, reserve_filled_at, reserve_checked_at "
                "FROM wallet_discoveries WHERE reserve_size IS NOT NULL ORDER BY wallet_name, id")
_RANGES = ("SELECT discovery_id, branch_index, MAX(address_index) AS reserved_through, "
           "MAX(CASE WHEN status = 'USED' THEN address_index END) AS used_through, "
           "SUM(CASE WHEN status = 'RESERVED' THEN 1 ELSE 0 END) AS reserved_count "
           "FROM address_reserve GROUP BY discovery_id, branch_index")


def level(free, size):
    if free <= 0:
        return "EXHAUSTED"
    if 2 * free <= size:
        return "LOW"
    return "OK"


def _worst(levels):
    return max(levels, key=_RANK.__getitem__, default="OK")


async def reserve_status(db):
    ranges = {(r["discovery_id"], r["branch_index"]): r for r in await rows(db, _RANGES)}
    wallets = {}
    for d in await rows(db, _DISCOVERIES):
        size = int(d["reserve_size"])
        branches = []
        for branch, name in BRANCHES:
            r = ranges.get((d["id"], branch)) or {}
            stored = d[f"branch{branch}_used_index"]
            used = max(v for v in (stored, r.get("used_through"), -1) if v is not None)
            through = r.get("reserved_through")
            through = used if through is None else max(int(through), used)
            free = through - used
            branches.append({"branch": name, "branch_index": branch, "size": size, "free": free,
                             "used_index": used, "reserved_through": through, "level": level(free, size)})
        entry = {"discovery_id": d["id"], "label": d["label"] or "", "script_type": d["script_type"],
                 "account_path": d["account_path"], "reserve_size": size,
                 "filled_at": d["reserve_filled_at"], "checked_at": d["reserve_checked_at"],
                 "branches": branches, "level": _worst(b["level"] for b in branches)}
        wallet = wallets.setdefault(d["wallet_name"], {"wallet_name": d["wallet_name"], "discoveries": []})
        wallet["discoveries"].append(entry)
    result = []
    for wallet in wallets.values():
        discoveries = wallet["discoveries"]
        wallet["level"] = _worst(d["level"] for d in discoveries)
        wallet["checked_at"] = min((d["checked_at"] for d in discoveries if d["checked_at"]), default=None)
        # Proposed size for the next discovery of this wallet (point 6).
        wallet["reserve_size"] = max(discoveries, key=lambda d: d["filled_at"] or "")["reserve_size"]
        result.append(wallet)
    return {"wallets": result, "level": _worst(w["level"] for w in result)}
