"""Forward-only v26: address reserve of discovered wallets (FEAT-ADDR-1).

Adds the table ``address_reserve``: per wallet discovery and branch, the next
*N* unused addresses after the highest used index, with derivation path and
index. The extended key itself is still never stored. Reserve rows are kept
apart from the registry: they are no ownership evidence and no inventory scope
until a recheck sees activity on them (status ``RESERVED`` -> ``USED``).

Adds to ``wallet_discoveries`` the reserve size chosen in the discovery dialog
(``reserve_size``), the highest used index per branch when the reserve was last
filled (``branch0_used_index`` / ``branch1_used_index``), and the times of the
last fill and of the last recheck that covered the reserve. Existing
discoveries keep NULL: they have no reserve until the wallet is discovered
again.
"""

_COLUMNS = {
    "reserve_size": "INTEGER",
    "branch0_used_index": "INTEGER",
    "branch1_used_index": "INTEGER",
    "reserve_filled_at": "TEXT",
    "reserve_checked_at": "TEXT",
}

_TABLE = """
CREATE TABLE IF NOT EXISTS address_reserve (
    address TEXT PRIMARY KEY,
    discovery_id INTEGER NOT NULL REFERENCES wallet_discoveries(id) ON DELETE CASCADE,
    wallet_name TEXT NOT NULL,
    branch_index INTEGER NOT NULL CHECK (branch_index IN (0, 1)),
    address_index INTEGER NOT NULL CHECK (address_index >= 0),
    derivation_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RESERVED' CHECK (status IN ('RESERVED', 'USED')),
    created_at TEXT NOT NULL,
    used_at TEXT
)"""

_INDEX = ("CREATE INDEX IF NOT EXISTS idx_address_reserve_discovery "
          "ON address_reserve(discovery_id, branch_index, address_index)")


async def migrate(conn):
    await conn.commit()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_TABLE)
        await conn.execute(_INDEX)
        cursor = await conn.execute("PRAGMA table_info(wallet_discoveries)")
        existing = {str(r[1]) for r in await cursor.fetchall()}
        for name, ddl in _COLUMNS.items():
            if name not in existing:
                await conn.execute(f"ALTER TABLE wallet_discoveries ADD COLUMN {name} {ddl}")
        await conn.execute("PRAGMA user_version = 26")
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
