"""Automatic database backup right before a schema migration (FEAT-BACKUP-1).

User records (acquisitions, origin decisions, no-acquisition anchors, exits)
cannot be rebuilt from the blockchain. ``Database.connect`` therefore calls
:func:`create` after it opened an existing database with an older schema and
before it changes anything in it:

* no backup for a new or empty database, for the current schema, or for a
  database newer than the program (``schema version mismatch`` as before);
* copy with SQLite's online backup API into
  ``<data>/backups/pre-migration-s<old>-s<new>-<UTC stamp>.db.partial``,
  ``journal_mode=DELETE``, ``integrity_check``, ``fsync``, then rename;
* **fail closed:** any problem raises :class:`PreMigrationBackupError`; the
  caller does not migrate. ``WAMS_SKIP_PREMIGRATION_BACKUP=1`` skips the backup.

Old backups are removed by :func:`prune` only after the migration succeeded. A
migration that fails on every container restart would otherwise push out the one
backup from before the first attempt. For the same reason a restart does not
add another copy of an unchanged database: :func:`create` then keeps the
existing identical file.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("lineage.db")

SKIP_ENV = "WAMS_SKIP_PREMIGRATION_BACKUP"
DIRECTORY = "backups"
KEEP = 3
RESERVE_RATIO = 0.10
RESERVE_BYTES = 50 * 1024 * 1024

_STAMP = "%Y%m%dT%H%M%SZ"
_NAME = re.compile(r"pre-migration-s[0-9]+-s[0-9]+-([0-9]{8}T[0-9]{6}Z)\.db")
_PARTIAL = re.compile(_NAME.pattern + r"\.partial(-journal|-wal|-shm)?")


class PreMigrationBackupError(RuntimeError):
    """The backup failed; the database must not be migrated."""


@dataclass(frozen=True)
class Backup:
    path: Path
    old: int
    new: int
    size: int
    reused: bool = False

    @property
    def relative(self) -> str:
        return f"{DIRECTORY}/{self.path.name}"


def skip_requested() -> bool:
    return (os.environ.get(SKIP_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def format_size(size: int) -> str:
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def create(db_path: str, old: int, new: int) -> Backup:
    """Back up the database (schema ``old``) before it is migrated to ``new``.

    Blocking; raises :class:`PreMigrationBackupError` after removing its own
    incomplete file. The source is opened read-only and is never changed."""
    source = Path(db_path).absolute()
    directory = source.parent / DIRECTORY
    partial: Optional[Path] = None
    try:
        _prepare_directory(directory)
        _remove_partials(directory)
        _check_space(source)
        target = _free_name(directory, old, new)
        partial = target.with_name(target.name + ".partial")
        _copy(source, partial, old)
        size = partial.stat().st_size
        existing = _identical(directory, partial, old, new)
        if existing is not None:
            _remove_partials(directory)
            logger.info(
                "pre-migration backup kept: %s/%s already holds this state (schema %d → %d, "
                "integrity ok, %s)", DIRECTORY, existing.name, old, new, format_size(size))
            return Backup(existing, old, new, size, reused=True)
        os.replace(partial, target)
        _fsync(directory)
    except (PreMigrationBackupError, OSError, sqlite3.Error) as exc:
        if partial is not None:
            _remove_partials(directory)
        raise PreMigrationBackupError(
            f"pre-migration backup failed, database not migrated and unchanged (schema {old}): "
            f"{exc}; target directory {directory}. Free up disk space or fix the cause and "
            f"start WAMS again. Only if you have a verified manual backup: set {SKIP_ENV}=1 "
            "in .env to start without this backup (see UPGRADE.md)"
        ) from exc
    logger.info("pre-migration backup written: %s/%s (schema %d → %d, integrity ok, %s)",
                DIRECTORY, target.name, old, new, format_size(size))
    return Backup(target, old, new, size)


def prune(current: Backup, keep: int = KEEP) -> list[str]:
    """Delete all but the newest ``keep`` backups; ``current`` always stays.

    Only regular files whose whole name matches the backup pattern are touched.
    A file that cannot be deleted is reported and does not stop the start."""
    removed = []
    try:
        others = [p for p in _backups(current.path.parent) if p.name != current.path.name]
        for path in others[:max(0, len(others) - (keep - 1))]:
            path.unlink()
            removed.append(path.name)
    except OSError as exc:
        logger.warning("old pre-migration backups could not be removed: %s", exc)
    return removed


def _prepare_directory(directory: Path) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    if stat.S_IMODE(directory.stat().st_mode) != 0o700:
        directory.chmod(0o700)


def _regular_files(directory: Path, pattern: re.Pattern) -> list[Path]:
    return [p for p in directory.iterdir()
            if pattern.fullmatch(p.name) and p.is_file() and not p.is_symlink()]


def _backups(directory: Path) -> list[Path]:
    """Backups of this module, oldest first (by the stamp in the name)."""
    return sorted(_regular_files(directory, _NAME),
                  key=lambda p: (_NAME.fullmatch(p.name).group(1), p.name))


def _remove_partials(directory: Path) -> None:
    """Incomplete files of this or an earlier, killed attempt."""
    try:
        for path in _regular_files(directory, _PARTIAL):
            path.unlink()
    except OSError as exc:
        logger.warning("incomplete pre-migration backup could not be removed: %s", exc)


def _check_space(source: Path) -> None:
    size = source.stat().st_size
    wal = Path(f"{source}-wal")
    if wal.exists():
        size += wal.stat().st_size
    needed = size + int(size * RESERVE_RATIO) + RESERVE_BYTES
    free = shutil.disk_usage(source.parent).free
    if free < needed:
        raise PreMigrationBackupError(
            f"not enough free disk space ({format_size(free)} free, {format_size(needed)} needed)")


def _free_name(directory: Path, old: int, new: int) -> Path:
    moment = datetime.now(timezone.utc)
    while True:
        target = directory / f"pre-migration-s{old}-s{new}-{moment.strftime(_STAMP)}.db"
        if not target.exists():
            return target
        moment += timedelta(seconds=1)


def _copy(source: Path, partial: Path, old: int) -> None:
    # Created by us first, so that the copy is never readable for others.
    os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    os.chmod(partial, 0o600)
    src = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(partial)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            result = _integrity(dst)
            if result != "ok":
                raise PreMigrationBackupError(f"integrity check of the copy failed: {result}")
            copied = dst.execute("PRAGMA user_version").fetchone()[0]
            if copied != old:
                raise PreMigrationBackupError(f"the copy has schema {copied}, expected {old}")
        finally:
            dst.close()
    finally:
        src.close()
    _fsync(partial)


def _integrity(conn: sqlite3.Connection) -> str:
    return str(conn.execute("PRAGMA integrity_check").fetchone()[0])


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _identical(directory: Path, partial: Path, old: int, new: int) -> Optional[Path]:
    """The newest backup of the same migration, if it has the same bytes."""
    prefix = f"pre-migration-s{old}-s{new}-"
    candidates = [p for p in _backups(directory) if p.name.startswith(prefix)]
    if not candidates:
        return None
    newest = candidates[-1]
    if newest.stat().st_size != partial.stat().st_size or _sha256(newest) != _sha256(partial):
        return None
    return newest


def _sha256(path: Path) -> bytes:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").digest()
