"""Domain logic for volume registration, atomic rebuilds and page lookup."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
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


def create_volume(volume_no: str, page_count: int, path: str | None = None) -> VolumeOut:
    """Register a brand-new volume; its number is consumed forever.

    The fresh volume is current and starts with every page mapping to itself.
    """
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
            created_at = utcnow()
            conn.execute(
                "INSERT INTO volumes (volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (volume_no, page_count, created_at),
            )
            pages = [(volume_no, p, volume_no, p) for p in range(1, page_count + 1)]
            conn.executemany(
                """INSERT INTO lineage (volume_no, page, origin_volume_no, origin_page)
                   VALUES (?, ?, ?, ?)""",
                pages,
            )
            conn.executemany(
                """INSERT INTO page_slots
                       (current_volume_no, current_page, origin_volume_no, origin_page)
                   VALUES (?, ?, ?, ?)""",
                pages,
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return VolumeOut(
        volume_no=volume_no,
        page_count=page_count,
        is_current=True,
        created_at=created_at,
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


def rebuild(req: RebuildRequest, path: str | None = None) -> RebuildOut:
    """Split current volumes and merge their page ranges into a new volume.

    Runs in one ``BEGIN IMMEDIATE`` transaction: readers keep seeing the
    previous allocation until the whole batch is committed, and any error
    rolls everything back.
    """
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            total = _validate_pieces(conn, req)
            created_at = utcnow()
            conn.execute(
                "INSERT INTO volumes (volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (req.new_volume_no, total, created_at),
            )
            rebuild_id = conn.execute(
                "INSERT INTO rebuilds (new_volume_no, page_count, created_at) VALUES (?, ?, ?)",
                (req.new_volume_no, total, created_at),
            ).lastrowid
            sources = sorted({p.volume_no for p in req.pieces})
            conn.executemany(
                "INSERT INTO rebuild_sources (rebuild_id, volume_no) VALUES (?, ?)",
                [(rebuild_id, v) for v in sources],
            )

            new_page = 1
            pieces_out: list[RebuildPieceOut] = []
            lineage_rows: list[tuple[object, ...]] = []
            slot_rows: list[tuple[object, ...]] = []
            for seq, piece in enumerate(req.pieces):
                rows = conn.execute(
                    """SELECT origin_volume_no, origin_page
                       FROM page_slots
                       WHERE current_volume_no = ? AND current_page BETWEEN ? AND ?
                       ORDER BY current_page""",
                    (piece.volume_no, piece.start, piece.end),
                ).fetchall()
                if len(rows) != piece.end - piece.start + 1:
                    raise RebuildConflict(
                        409,
                        f"source volume {piece.volume_no!r} page range "
                        f"{piece.start}..{piece.end} is not fully allocatable",
                    )
                for offset, r in enumerate(rows):
                    out_page = new_page + offset
                    identity = (r["origin_volume_no"], r["origin_page"])
                    lineage_rows.append((req.new_volume_no, out_page, *identity))
                    slot_rows.append((req.new_volume_no, out_page, *identity))
                new_end = new_page + len(rows) - 1
                pieces_out.append(
                    RebuildPieceOut(
                        source_volume_no=piece.volume_no,
                        source_start=piece.start,
                        source_end=piece.end,
                        new_start=new_page,
                        new_end=new_end,
                    )
                )
                conn.execute(
                    """INSERT INTO rebuild_pieces
                           (rebuild_id, seq, source_volume_no, source_start, source_end,
                            new_start, new_end)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (rebuild_id, seq, piece.volume_no, piece.start, piece.end,
                     new_page, new_end),
                )
                new_page = new_end + 1

            conn.executemany(
                """INSERT INTO lineage (volume_no, page, origin_volume_no, origin_page)
                   VALUES (?, ?, ?, ?)""",
                lineage_rows,
            )
            # Free the source slots before inserting the new ones: the UNIQUE
            # (origin_volume_no, origin_page) constraint forbids a page from
            # sitting in two current volumes at once.
            for volume_no in sources:
                conn.execute(
                    "DELETE FROM page_slots WHERE current_volume_no = ?", (volume_no,)
                )
            conn.executemany(
                """INSERT INTO page_slots
                       (current_volume_no, current_page, origin_volume_no, origin_page)
                   VALUES (?, ?, ?, ?)""",
                slot_rows,
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    return RebuildOut(
        rebuild_id=rebuild_id,
        new_volume_no=req.new_volume_no,
        page_count=total,
        created_at=datetime.fromisoformat(created_at),
        pieces=pieces_out,
    )


@contextmanager
def _read_snapshot(path: str | None) -> Iterator[sqlite3.Connection]:
    """Pin one SQLite read transaction across the whole lookup.

    Under WAL a reader keeps a consistent snapshot for the transaction's
    lifetime: a rebuild committing mid-query is invisible until the next
    query, so one response never mixes pre- and post-rebuild state. A plain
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
