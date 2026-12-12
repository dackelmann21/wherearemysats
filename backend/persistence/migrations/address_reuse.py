"""Forward-only v29: address reuse marking (FEAT-REUSE-1).

* Index ``idx_outpoints_address_txid`` on ``outpoints(address, txid, amount_sats)``
  for addresses with a value: the local reuse count (distinct receiving
  transactions per address, a lower bound) reads only this index.
* Table ``address_reuse_checks``: the result of the complete check of one
  address on the own node (``scanblocks``) or a local Electrs - number of
  confirmed receiving transactions, block height and hash of the check, time
  and source. Derived data only, never a source of truth; a later check
  replaces the row.
"""

_INDEX = ("CREATE INDEX IF NOT EXISTS idx_outpoints_address_txid ON outpoints(address, txid, amount_sats) "
          "WHERE address IS NOT NULL")

_TABLE = """
CREATE TABLE IF NOT EXISTS address_reuse_checks (
    address TEXT PRIMARY KEY,
    receive_tx_count INTEGER NOT NULL CHECK (receive_tx_count >= 0),
    checked_height INTEGER NOT NULL CHECK (checked_height >= 0),
    checked_block_hash TEXT,
    checked_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('bitcoin_core_scanblocks', 'electrs'))
)"""


async def migrate(conn):
    await conn.commit()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_INDEX)
        await conn.execute(_TABLE)
        await conn.execute("PRAGMA user_version = 29")
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
