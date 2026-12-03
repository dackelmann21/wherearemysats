"""Forward-only v27: exit marks of current UTXOs (FEAT-EXIT-1).

Adds the table ``exit_marks``: one row per outpoint the user marked "for
exit" in the Wallet Inventory. It stores the user's mark and what the recheck
observed about it, never an Exit or a sale:

* ``MARKED``  - marked, not seen spent;
* ``SPENT``   - seen spent; ``spending_txid`` is the spending transaction when
  known (node lookup or a manually entered TXID that spends the outpoint),
  NULL when it could not be determined (no ``txospenderindex``);
* ``NO_EXIT`` - the user closed the mark without an Exit ("spent, no exit").

"Done by Exit X" is not stored: it is derived from the Exchange Exit of the
spending transaction, so deleting that Exit reopens the confirmation.
"""

_HEX64 = "length({c}) = 64 AND {c} = lower({c}) AND {c} NOT GLOB '*[^0-9a-f]*'"

_TABLE = f"""
CREATE TABLE IF NOT EXISTS exit_marks (
    txid TEXT NOT NULL CHECK ({_HEX64.format(c='txid')}),
    vout INTEGER NOT NULL CHECK (vout >= 0),
    status TEXT NOT NULL DEFAULT 'MARKED' CHECK (status IN ('MARKED', 'SPENT', 'NO_EXIT')),
    marked_at TEXT NOT NULL,
    spending_txid TEXT CHECK (spending_txid IS NULL OR ({_HEX64.format(c='spending_txid')})),
    spending_source TEXT CHECK (spending_source IS NULL OR spending_source IN ('NODE', 'MANUAL')),
    spent_detected_at TEXT,
    closed_at TEXT,
    PRIMARY KEY (txid, vout)
)"""

_INDEX = "CREATE INDEX IF NOT EXISTS idx_exit_marks_spending ON exit_marks(spending_txid)"


async def migrate(conn):
    await conn.commit()
    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(_TABLE)
        await conn.execute(_INDEX)
        await conn.execute("PRAGMA user_version = 27")
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
