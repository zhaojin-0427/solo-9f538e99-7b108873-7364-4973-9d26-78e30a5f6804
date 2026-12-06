"""SQLite persistence for the volume-page ledger.

Data model
----------
``volumes``
    Every volume number ever used. Volume numbers are never reused:
    ``rebuilds.new_volume_no`` is UNIQUE and a rebuild also asserts the target
    does not exist in ``volumes`` before inserting. ``page_count`` is the
    volume's own page count (how many pages it had when it was created).

``rebuilds`` / ``rebuild_sources`` / ``rebuild_pieces``
    Commit record, audit trail and the mapping between each rebuild's output
    page ranges and the source page ranges consumed. A rebuild either exists
    in full or not at all (single transaction).

``lineage``
    For every volume ever created, maps its page number to the stable identity
    ``(origin_volume_no, origin_page)`` of the physical page. An original
    volume maps each page to itself; a rebuilt volume maps its new pages to the
    source pages' identities. This is what lets a lookup for *any* historical
    volume number resolve across one or many rebuilds.

``page_slots``
    Current location of each physical page: ``(current_volume_no,
    current_page)`` for ``(origin_volume_no, origin_page)``. Only *current*
    volumes have rows here. A page that has been rebuilt exists exactly once,
    in the newest volume that consumed it; the UNIQUE constraint on
    ``(origin_volume_no, origin_page)`` enforces that at the database level.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DB_PATH = os.environ.get("ARCHIVE_DB_PATH", "/data/archive.sqlite3")
BUSY_TIMEOUT_MS = 15_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
    volume_no   TEXT PRIMARY KEY,
    page_count  INTEGER NOT NULL CHECK (page_count >= 1),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rebuilds (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    new_volume_no TEXT NOT NULL UNIQUE REFERENCES volumes(volume_no),
    page_count    INTEGER NOT NULL CHECK (page_count >= 1),
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rebuild_sources (
    rebuild_id INTEGER NOT NULL REFERENCES rebuilds(id) ON DELETE CASCADE,
    volume_no  TEXT NOT NULL,
    PRIMARY KEY (rebuild_id, volume_no)
);

CREATE TABLE IF NOT EXISTS rebuild_pieces (
    rebuild_id       INTEGER NOT NULL REFERENCES rebuilds(id) ON DELETE CASCADE,
    seq              INTEGER NOT NULL,
    source_volume_no TEXT NOT NULL,
    source_start     INTEGER NOT NULL,
    source_end       INTEGER NOT NULL,
    new_start        INTEGER NOT NULL,
    new_end          INTEGER NOT NULL,
    PRIMARY KEY (rebuild_id, seq)
);

CREATE TABLE IF NOT EXISTS lineage (
    volume_no        TEXT NOT NULL REFERENCES volumes(volume_no) ON DELETE CASCADE,
    page             INTEGER NOT NULL CHECK (page >= 1),
    origin_volume_no TEXT NOT NULL,
    origin_page      INTEGER NOT NULL CHECK (origin_page >= 1),
    PRIMARY KEY (volume_no, page)
);

CREATE INDEX IF NOT EXISTS idx_lineage_origin
    ON lineage (origin_volume_no, origin_page);

CREATE TABLE IF NOT EXISTS page_slots (
    current_volume_no TEXT NOT NULL REFERENCES volumes(volume_no) ON DELETE CASCADE,
    current_page      INTEGER NOT NULL CHECK (current_page >= 1),
    origin_volume_no  TEXT NOT NULL,
    origin_page       INTEGER NOT NULL CHECK (origin_page >= 1),
    PRIMARY KEY (current_volume_no, current_page),
    UNIQUE (origin_volume_no, origin_page)
);
"""

_schema_lock = threading.Lock()
_initialized: set[str] = set()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys=ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    with _schema_lock:
        if path not in _initialized:
            conn.executescript(SCHEMA)
            _initialized.add(path)
    return conn


def init_db(path: str | None = None) -> None:
    conn = _connect(path or DB_PATH)
    conn.close()


@contextmanager
def connection(path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = _connect(path or DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


class RebuildConflict(Exception):
    """A request cannot be applied; the previous allocation stays in place."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
