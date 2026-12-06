"""Domain logic for volume registration, atomic rebuilds and page lookup.

Concurrency model for ``rebuild``
--------------------------------
A rebuild is split into two phases so that a large batch never holds the
SQLite write lock while it verifies source volumes or computes segment page
numbers:

1. **Plan (lock-free reads).** The request's segments are validated against a
   read-only WAL snapshot and each segment's output range is computed from
   its length in request order. This phase issues no ``BEGIN IMMEDIATE`` and
   writes nothing, so other counters can register new volumes or commit
   unrelated rebuilds at the same time.

2. **Commit (short write transaction).** ``BEGIN IMMEDIATE`` acquires the
   serialized writer lock; the whole validation is re-run against the
   current committed state. If another batch consumed any source volume
   first, or another registration/rebuild took the new volume number, the
   batch raises 409 and the transaction rolls back as one unit — the rejected
   batch never inserted its new volume number, and sources nobody else
   touched stay current and rebuildable.

On success the new ``volumes`` row, the ``rebuilds`` audit record, every
``lineage`` mapping and the new ``page_slots`` rows commit together.

Memory bound
------------
Page-level identity copies are done with set-based ``INSERT ... SELECT``
statements inside SQLite: Python never materialises one tuple per page.
Python-side temporary memory for a rebuild is therefore O(number of
segments/pieces) plus fixed statement overhead — with the same segment
count the peak is a fixed bound independent of total page count.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator

from .db import RebuildConflict, connection, utcnow
from .models import (
    CurrentSegment,
    PageLookupResponse,
    RebuildOut,
    RebuildPieceOut,
    RebuildRequest,
    VolumeOut,
)

# Fixed chunk size for the per-page self-mapping inserts used when a brand
# new volume is registered. Peak Python memory there is O(CHUNK) tuples,
# never O(page_count).
_PAGE_INSERT_CHUNK = 4096


def create_volume(volume_no: str, page_count: int, path: str | None = None) -> VolumeOut:
    """Register a brand-new volume; its number is consumed forever.

    The fresh volume is current and starts with every page mapping to itself.
    Page rows are inserted in fixed-size chunks so Python temporary memory
    stays bounded regardless of the page count.
    """
    created_at = utcnow()
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute(
                "SELECT 1 FROM volumes WHERE volume_no = ?", (volume_no,)
            ).fetchone():
                raise RebuildConflict(
                    409,
                    f"volume number {volume_no!r} has already been used; numbers are never reused",
                )
            conn.execute(
                "INSERT INTO volumes (volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (volume_no, page_count, created_at),
            )
            _insert_self_pages(conn, volume_no, page_count)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return VolumeOut(
        volume_no=volume_no,
        page_count=page_count,
        is_current=True,
        created_at=datetime.fromisoformat(created_at),
    )


def _insert_self_pages(conn: sqlite3.Connection, volume_no: str, page_count: int) -> None:
    """Insert lineage + page_slots rows mapping every page of a new volume to itself."""
    for lo in range(1, page_count + 1, _PAGE_INSERT_CHUNK):
        hi = min(page_count, lo + _PAGE_INSERT_CHUNK - 1)
        rows = [(volume_no, p, volume_no, p) for p in range(lo, hi + 1)]
        conn.executemany(
            """INSERT INTO lineage (volume_no, page, origin_volume_no, origin_page)
               VALUES (?, ?, ?, ?)""",
            rows,
        )
        conn.executemany(
            """INSERT INTO page_slots
                   (current_volume_no, current_page, origin_volume_no, origin_page)
               VALUES (?, ?, ?, ?)""",
            rows,
        )


def list_volumes(path: str | None = None) -> list[VolumeOut]:
    with connection(path) as conn:
        rows = conn.execute(
            """SELECT v.volume_no, v.page_count, v.created_at,
                      EXISTS(SELECT 1 FROM page_slots s
                             WHERE s.current_volume_no = v.volume_no) AS is_current
               FROM volumes v
               ORDER BY v.created_at, v.volume_no"""
        ).fetchall()
    return [
        VolumeOut(
            volume_no=r["volume_no"],
            page_count=r["page_count"],
            is_current=bool(r["is_current"]),
            created_at=datetime.fromisoformat(r["created_at"]),
        )
        for r in rows
    ]


def _validate_pieces(conn: sqlite3.Connection, req: RebuildRequest) -> int:
    """Validate the whole batch against current state; return the new page count.

    Every source volume must still be current (all its pages still in place),
    and every one of its pages must be allocated exactly once across the
    batch: no gaps, no overlaps, no out-of-range. Any problem raises without
    having written a single row.

    This is a pure read check and is safe to run both in the lock-free plan
    phase and again inside the ``BEGIN IMMEDIATE`` commit transaction.
    """
    grouped: dict[str, list[tuple[int, int]]] = {}
    for piece in req.pieces:
        grouped.setdefault(piece.volume_no, []).append((piece.start, piece.end))

    if conn.execute(
        "SELECT 1 FROM volumes WHERE volume_no = ?", (req.new_volume_no,)
    ).fetchone():
        raise RebuildConflict(
            409,
            f"volume number {req.new_volume_no!r} has already been used; numbers are never reused",
        )

    total = 0
    for volume_no, ranges in grouped.items():
        row = conn.execute(
            "SELECT page_count FROM volumes WHERE volume_no = ?", (volume_no,)
        ).fetchone()
        if row is None:
            raise RebuildConflict(409, f"source volume {volume_no!r} does not exist")
        page_count = row["page_count"]
        current_pages = conn.execute(
            "SELECT COUNT(*) FROM page_slots WHERE current_volume_no = ?", (volume_no,)
        ).fetchone()[0]
        if current_pages != page_count:
            raise RebuildConflict(
                409,
                f"source volume {volume_no!r} is no longer current: its pages were "
                "already split into another volume",
            )

        ranges.sort()
        expected = 1
        for start, end in ranges:
            if start != expected:
                raise RebuildConflict(
                    409,
                    f"pages of {volume_no!r} must each be allocated exactly once; "
                    f"expected next page {expected}, got {start}",
                )
            if end > page_count:
                raise RebuildConflict(
                    409,
                    f"segment {start}..{end} exceeds volume {volume_no!r} page count {page_count}",
                )
            expected = end + 1
            total += end - start + 1
        if expected != page_count + 1:
            raise RebuildConflict(
                409,
                f"pages of {volume_no!r} must each be allocated exactly once; "
                f"segments cover {ranges[0][0]}..{ranges[-1][1]} of {page_count} pages",
            )
    return total


@dataclass(frozen=True)
class _PiecePlan:
    """One request segment with its precomputed output page range."""

    seq: int
    volume_no: str
    source_start: int
    source_end: int
    new_start: int
    new_end: int

    @property
    def length(self) -> int:
        return self.source_end - self.source_start + 1


def _build_layout(req: RebuildRequest) -> list[_PiecePlan]:
    """Assign consecutive new page numbers in request (output) order.

    Pure arithmetic over the segment list: O(number of segments), never
    touching the database or the total page count.
    """
    layout: list[_PiecePlan] = []
    new_page = 1
    for seq, piece in enumerate(req.pieces):
        length = piece.end - piece.start + 1
        layout.append(
            _PiecePlan(
                seq=seq,
                volume_no=piece.volume_no,
                source_start=piece.start,
                source_end=piece.end,
                new_start=new_page,
                new_end=new_page + length - 1,
            )
        )
        new_page += length
    return layout


def _plan_rebuild(req: RebuildRequest, path: str | None) -> tuple[list[_PiecePlan], int]:
    """Phase 1: verify against a read snapshot without taking the write lock.

    While this runs — including the checks that a large batch needs and the
    computation of every segment's new page range — other connections are
    free to register volumes or commit unrelated rebuilds.
    """
    with _read_snapshot(path) as conn:
        total = _validate_pieces(conn, req)
    layout = _build_layout(req)
    return layout, total


def _commit_rebuild(
    req: RebuildRequest, layout: list[_PiecePlan], total: int, path: str | None
) -> tuple[int, str]:
    """Phase 2: re-check under the writer lock and apply the whole batch atomically.

    The re-validation is the optimistic concurrency gate: a plan that was
    valid in phase 1 can be stale by commit time if a competing batch consumed
    one of the source volumes or took ``new_volume_no``. Any conflict or
    write error rolls the entire batch back, so no partial state and no
    consumed target number remain.
    """
    created_at = utcnow()
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Authoritative conflict check against the state as it is now,
            # while holding the serialized write lock.
            _validate_pieces(conn, req)

            conn.execute(
                "INSERT INTO volumes (volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (req.new_volume_no, total, created_at),
            )
            rebuild_id = conn.execute(
                "INSERT INTO rebuilds (new_volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (req.new_volume_no, total, created_at),
            ).lastrowid
            sources = sorted({plan.volume_no for plan in layout})
            conn.executemany(
                "INSERT INTO rebuild_sources (rebuild_id, volume_no) VALUES (?, ?)",
                [(rebuild_id, volume_no) for volume_no in sources],
            )

            for plan in layout:
                conn.execute(
                    """INSERT INTO rebuild_pieces
                           (rebuild_id, seq, source_volume_no, source_start, source_end,
                            new_start, new_end)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rebuild_id,
                        plan.seq,
                        plan.volume_no,
                        plan.source_start,
                        plan.source_end,
                        plan.new_start,
                        plan.new_end,
                    ),
                )

            # Carry each source page's stable identity into the new volume's
            # lineage with set-based SQL. The output page is derived from the
            # source page position and the precomputed segment offset, so the
            # mapping is exact without streaming rows through Python.
            for plan in layout:
                cursor = conn.execute(
                    """INSERT INTO lineage
                               (volume_no, page, origin_volume_no, origin_page)
                           SELECT ?, ? + (current_page - ?),
                                  origin_volume_no, origin_page
                           FROM page_slots
                           WHERE current_volume_no = ?
                             AND current_page BETWEEN ? AND ?""",
                    (
                        req.new_volume_no,
                        plan.new_start,
                        plan.source_start,
                        plan.volume_no,
                        plan.source_start,
                        plan.source_end,
                    ),
                )
                if cursor.rowcount != plan.length:
                    raise RebuildConflict(
                        409,
                        f"source volume {plan.volume_no!r} page range "
                        f"{plan.source_start}..{plan.source_end} is not fully allocatable",
                    )

            # The lineage of the new volume now holds exactly one row per
            # output page with its stable identity. Remove the source slots
            # first: the UNIQUE (origin_volume_no, origin_page) constraint
            # forbids a physical page existing in two current volumes at
            # once, and the new slots are built from the just-written lineage.
            for volume_no in sources:
                conn.execute(
                    "DELETE FROM page_slots WHERE current_volume_no = ?",
                    (volume_no,),
                )
            cursor = conn.execute(
                """INSERT INTO page_slots
                           (current_volume_no, current_page, origin_volume_no, origin_page)
                       SELECT volume_no, page, origin_volume_no, origin_page
                       FROM lineage
                       WHERE volume_no = ?""",
                (req.new_volume_no,),
            )
            if cursor.rowcount != total:
                raise RebuildConflict(
                    409,
                    f"rebuild {req.new_volume_no!r} page slots are incomplete "
                    f"({cursor.rowcount} of {total})",
                )

            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return rebuild_id, created_at


def rebuild(req: RebuildRequest, path: str | None = None) -> RebuildOut:
    """Split current volumes and merge their page ranges into a new volume.

    Lock-free planning first, then a single atomic ``BEGIN IMMEDIATE``
    commit with a final conflict re-check. A lost race (source consumed by
    another batch, or target number taken) raises 409 and rolls the whole
    batch back; the rejected batch never occupies its new volume number and
    leaves untouched source volumes queryable and rebuildable.
    """
    layout, total = _plan_rebuild(req, path)
    rebuild_id, created_at = _commit_rebuild(req, layout, total, path)

    return RebuildOut(
        rebuild_id=rebuild_id,
        new_volume_no=req.new_volume_no,
        page_count=total,
        created_at=datetime.fromisoformat(created_at),
        pieces=[
            RebuildPieceOut(
                source_volume_no=plan.volume_no,
                source_start=plan.source_start,
                source_end=plan.source_end,
                new_start=plan.new_start,
                new_end=plan.new_end,
            )
            for plan in layout
        ],
    )


@contextmanager
def _read_snapshot(path: str | None) -> Iterator[sqlite3.Connection]:
    """Pin one SQLite read transaction across a read-only phase.

    Under WAL a reader keeps a consistent snapshot for the transaction's
    lifetime: a rebuild committing mid-read is invisible until the next
    query, so one phase never mixes pre- and post-rebuild state. A plain
    deferred ``BEGIN`` means readers never block the writer.
    """
    with connection(path) as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.execute("ROLLBACK")


def lookup_pages(
    volume_no: str, start: int, end: int, path: str | None = None
) -> PageLookupResponse:
    """Resolve pages ``start..end`` of any historical volume number.

    Each requested page is mapped through ``lineage`` to its stable identity
    ``(origin_volume_no, origin_page)``, then joined to ``page_slots`` for its
    current volume and page. Because identities are carried forward by every
    rebuild, this resolves across arbitrarily many successive rebuilds. The
    result is grouped into contiguous runs and returned in original page
    order.
    """
    if end < start:
        raise RebuildConflict(422, "end must be >= start")

    with _read_snapshot(path) as conn:
        vol = conn.execute(
            "SELECT page_count FROM volumes WHERE volume_no = ?", (volume_no,)
        ).fetchone()
        if vol is None:
            raise RebuildConflict(404, f"volume {volume_no!r} has never been used")
        page_count = vol["page_count"]
        if start > page_count or end > page_count:
            raise RebuildConflict(
                422,
                f"requested pages {start}..{end} exceed volume {volume_no!r} "
                f"page count {page_count}",
            )

        rows = conn.execute(
            """SELECT l.page AS source_page, s.current_volume_no, s.current_page
               FROM lineage l
               JOIN page_slots s
                 ON s.origin_volume_no = l.origin_volume_no
                AND s.origin_page = l.origin_page
               WHERE l.volume_no = ? AND l.page BETWEEN ? AND ?
               ORDER BY l.page""",
            (volume_no, start, end),
        ).fetchall()
        as_of = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS as_of FROM rebuilds"
        ).fetchone()["as_of"]

    if len(rows) != end - start + 1:
        raise RebuildConflict(
            409,
            f"volume {volume_no!r} pages {start}..{end} are not fully allocatable; "
            "the allocation is inconsistent",
        )

    segments: list[CurrentSegment] = []
    for r in rows:
        src_page = r["source_page"]
        cur_vol = r["current_volume_no"]
        cur_page = r["current_page"]
        if (
            segments
            and segments[-1].current_volume_no == cur_vol
            and segments[-1].source_end + 1 == src_page
            and segments[-1].current_end + 1 == cur_page
        ):
            segments[-1].source_end = src_page
            segments[-1].current_end = cur_page
            continue
        segments.append(
            CurrentSegment(
                source_start=src_page,
                source_end=src_page,
                current_volume_no=cur_vol,
                current_start=cur_page,
                current_end=cur_page,
            )
        )

    return PageLookupResponse(
        volume_no=volume_no,
        start=start,
        end=end,
        as_of_rebuild_id=as_of,
        segments=segments,
    )


def rebuild_history(volume_no: str, path: str | None = None) -> list[dict]:
    with connection(path) as conn:
        rows = conn.execute(
            """SELECT r.id AS rebuild_id, r.new_volume_no, r.created_at
               FROM rebuilds r
               JOIN rebuild_sources rs ON rs.rebuild_id = r.id
               WHERE rs.volume_no = ?
               ORDER BY r.id DESC""",
            (volume_no,),
        ).fetchall()
    return [dict(r) for r in rows]
