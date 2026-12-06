from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import db as db_module
from app import service
from app.db import RebuildConflict, connection
from app.main import app
from app.models import RebuildPieceIn, RebuildRequest


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "archive.sqlite3")
    monkeypatch.setattr(db_module, "DB_PATH", path)
    # Schema cache is keyed by path; clear it so each temp DB is initialized.
    monkeypatch.setattr(db_module, "_initialized", set())
    return path


@pytest.fixture()
def client(db_path):
    with TestClient(app) as c:
        yield c


def create(client, volume_no: str, page_count: int) -> None:
    r = client.post("/volumes", json={"volume_no": volume_no, "page_count": page_count})
    assert r.status_code == 201, r.text


def rebuild(client, new_volume_no: str, pieces: list[dict]):
    return client.post(
        "/rebuilds",
        json={"new_volume_no": new_volume_no, "pieces": pieces},
    )


def lookup(client, volume_no: str, start: int, end: int):
    return client.get(f"/volumes/{volume_no}/pages", params={"start": start, "end": end})


# ---------------------------------------------------------------- volume basics


def test_register_volume_lists_as_current(client):
    create(client, "A", 10)
    body = client.get("/volumes").json()
    assert body == [
        {
            "volume_no": "A",
            "page_count": 10,
            "is_current": True,
            "created_at": body[0]["created_at"],
        }
    ]


def test_volume_number_cannot_be_reused(client):
    create(client, "A", 10)
    r = client.post("/volumes", json={"volume_no": "A", "page_count": 3})
    assert r.status_code == 409


def test_volume_number_cannot_be_reused_as_rebuild_target(client):
    create(client, "A", 5)
    create(client, "B", 5)
    r = rebuild(client, "A", [{"volume_no": "A", "start": 1, "end": 5},
                              {"volume_no": "B", "start": 1, "end": 5}])
    assert r.status_code == 409


# -------------------------------------------------------------------- rebuilds


def test_rebuild_requires_every_source_page_exactly_once(client):
    create(client, "A", 10)
    create(client, "B", 10)

    # Missing pages 9..10 of A.
    r = rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 8},
                              {"volume_no": "B", "start": 1, "end": 10}])
    assert r.status_code == 409
    assert "exactly once" in r.json()["detail"]

    # Overlapping pages 1..5 and 4..10 of A.
    r = rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 5},
                              {"volume_no": "A", "start": 4, "end": 10},
                              {"volume_no": "B", "start": 1, "end": 10}])
    assert r.status_code == 409

    # Gap in the middle.
    r = rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 3},
                              {"volume_no": "A", "start": 5, "end": 10},
                              {"volume_no": "B", "start": 1, "end": 10}])
    assert r.status_code == 409

    # Nothing was committed: C must not exist and A/B remain current.
    assert [v["volume_no"] for v in client.get("/volumes").json()] == ["A", "B"]
    assert lookup(client, "A", 1, 10).status_code == 200


def test_rebuild_rejects_non_current_source(client):
    create(client, "A", 5)
    r = rebuild(client, "B", [{"volume_no": "A", "start": 1, "end": 5}])
    assert r.status_code == 201
    # A was fully consumed; it cannot be rebuilt again.
    r = rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 5}])
    assert r.status_code == 409
    assert "no longer current" in r.json()["detail"]


def test_failed_batch_keeps_previous_allocation(client):
    create(client, "A", 6)
    create(client, "B", 4)
    # Great success: A1-3 + B1-4 + A4-6 -> C (pages 1..10)
    r = rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 3},
                              {"volume_no": "B", "start": 1, "end": 4},
                              {"volume_no": "A", "start": 4, "end": 6}])
    assert r.status_code == 201, r.text

    before = lookup(client, "A", 1, 6).json()

    # Now attempt a broken batch that consumes C plus a page out of range.
    r = rebuild(client, "D", [{"volume_no": "C", "start": 1, "end": 10},
                              {"volume_no": "A", "start": 1, "end": 1}])
    assert r.status_code == 409

    after = lookup(client, "A", 1, 6).json()
    assert after == before
    assert lookup(client, "C", 1, 10).status_code == 200


# ------------------------------------------------------------- split then merge


def test_split_then_merge_new_volume_starts_at_page_one(client):
    create(client, "A", 10)
    create(client, "B", 10)
    r = rebuild(client, "C", [{"volume_no": "A", "start": 6, "end": 10},
                              {"volume_no": "B", "start": 1, "end": 10},
                              {"volume_no": "A", "start": 1, "end": 5}])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["page_count"] == 20
    assert body["pieces"] == [
        {"source_volume_no": "A", "source_start": 6, "source_end": 10,
         "new_start": 1, "new_end": 5},
        {"source_volume_no": "B", "source_start": 1, "source_end": 10,
         "new_start": 6, "new_end": 15},
        {"source_volume_no": "A", "source_start": 1, "source_end": 5,
         "new_start": 16, "new_end": 20},
    ]

    # Old volume A now maps to C in two segments, in original page order.
    a = lookup(client, "A", 1, 10).json()
    assert a["segments"] == [
        {"source_start": 1, "source_end": 5,
         "current_volume_no": "C", "current_start": 16, "current_end": 20},
        {"source_start": 6, "source_end": 10,
         "current_volume_no": "C", "current_start": 1, "current_end": 5},
    ]
    # Old volume B maps contiguously.
    b = lookup(client, "B", 1, 10).json()
    assert b["segments"] == [
        {"source_start": 1, "source_end": 10,
         "current_volume_no": "C", "current_start": 6, "current_end": 15},
    ]
    # New volume C maps to itself.
    c = lookup(client, "C", 1, 20).json()
    assert len(c["segments"]) == 1 and c["segments"][0]["current_volume_no"] == "C"


def test_subrange_lookup_returns_only_requested_pages(client):
    create(client, "A", 10)
    create(client, "B", 10)
    rebuild(client, "C", [{"volume_no": "A", "start": 6, "end": 10},
                          {"volume_no": "B", "start": 1, "end": 10},
                          {"volume_no": "A", "start": 1, "end": 5}])
    body = lookup(client, "A", 3, 7).json()
    assert body["segments"] == [
        {"source_start": 3, "source_end": 5,
         "current_volume_no": "C", "current_start": 18, "current_end": 20},
        {"source_start": 6, "source_end": 7,
         "current_volume_no": "C", "current_start": 1, "current_end": 2},
    ]


def test_lookup_spans_multiple_rebuilds(client):
    create(client, "A", 10)
    create(client, "B", 10)
    # A + B -> C
    rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 10},
                          {"volume_no": "B", "start": 1, "end": 10}])
    # C -> D, reverse the page order in two halves
    r = rebuild(client, "D", [{"volume_no": "C", "start": 11, "end": 20},
                              {"volume_no": "C", "start": 1, "end": 10}])
    assert r.status_code == 201, r.text

    # Querying the original A page 1..5 now resolves through C into D.
    a = lookup(client, "A", 1, 5).json()
    assert a["segments"] == [
        {"source_start": 1, "source_end": 5,
         "current_volume_no": "D", "current_start": 11, "current_end": 15},
    ]
    # And B pages 1..5 (which were C pages 11..15) are now D pages 1..5.
    b = lookup(client, "B", 1, 5).json()
    assert b["segments"] == [
        {"source_start": 1, "source_end": 5,
         "current_volume_no": "D", "current_start": 1, "current_end": 5},
    ]
    # C's own historical page numbers still work too.
    c = lookup(client, "C", 11, 20).json()
    assert c["segments"] == [
        {"source_start": 11, "source_end": 20,
         "current_volume_no": "D", "current_start": 1, "current_end": 10},
    ]


def test_rebuild_history_lists_participating_rebuilds(client):
    create(client, "A", 4)
    create(client, "B", 4)
    rebuild(client, "C", [{"volume_no": "A", "start": 1, "end": 4},
                          {"volume_no": "B", "start": 1, "end": 4}])
    rebuild(client, "D", [{"volume_no": "C", "start": 1, "end": 8}])
    history = client.get("/volumes/A/history").json()
    assert len(history) == 1
    assert history[0]["new_volume_no"] == "C"
    assert client.get("/rebuilds/1").json()["new_volume_no"] == "C"


# ----------------------------------------------------------------- lookup errors


def test_lookup_unknown_and_out_of_range(client):
    create(client, "A", 10)
    assert lookup(client, "NOPE", 1, 1).status_code == 404
    assert lookup(client, "A", 0, 3).status_code == 422
    assert lookup(client, "A", 5, 4).status_code == 422
    assert lookup(client, "A", 8, 12).status_code == 422


# ------------------------------------------------------------------ concurrency


def test_concurrent_rebuilds_using_same_source_only_first_wins(db_path):
    service.create_volume("A", 10, path=db_path)
    service.create_volume("B", 10, path=db_path)

    results: list = []
    barrier = threading.Barrier(2)

    def worker(target: str, sleep_before: float):
        time.sleep(sleep_before)
        barrier.wait()
        try:
            results.append(
                ("ok", service.rebuild(RebuildRequest(
                    new_volume_no=target,
                    pieces=[RebuildPieceIn(volume_no="A", start=1, end=10)],
                ), path=db_path))
            )
        except RebuildConflict as exc:
            results.append(("conflict", exc.status_code))

    threads = [threading.Thread(target=worker, args=("C", 0.0)),
               threading.Thread(target=worker, args=("D", 0.0))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    oks = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(oks) == 1, results
    assert len(conflicts) == 1, results
    assert conflicts[0][1] == 409

    # Only the winner's new volume exists and holds A's pages.
    winner = oks[0][1].new_volume_no
    loser = "D" if winner == "C" else "C"
    volumes = {v.volume_no: v for v in service.list_volumes(path=db_path)}
    assert volumes[winner].is_current is True
    assert loser not in volumes
    body = service.lookup_pages("A", 1, 10, path=db_path)
    assert {s.current_volume_no for s in body.segments} == {winner}


def test_lookup_uses_one_snapshot_while_rebuild_commits(db_path):
    """A read transaction must not observe a rebuild that commits mid-query."""
    service.create_volume("A", 5, path=db_path)

    with connection(db_path) as reader:
        reader.execute("BEGIN")
        try:
            before = reader.execute(
                "SELECT COUNT(*) FROM page_slots WHERE current_volume_no = 'A'"
            ).fetchone()[0]
            assert before == 5

            # Commit a rebuild from another connection while the read txn is open.
            service.rebuild(RebuildRequest(
                new_volume_no="B",
                pieces=[RebuildPieceIn(volume_no="A", start=1, end=5)],
            ), path=db_path)

            after = reader.execute(
                "SELECT COUNT(*) FROM page_slots WHERE current_volume_no = 'A'"
            ).fetchone()[0]
            # Still the pre-rebuild snapshot: A keeps all five slots.
            assert after == 5
            assert reader.execute(
                "SELECT COUNT(*) FROM page_slots WHERE current_volume_no = 'B'"
            ).fetchone()[0] == 0
        finally:
            reader.execute("ROLLBACK")

    # A fresh query sees the committed rebuild.
    fresh = service.lookup_pages("A", 1, 5, path=db_path)
    assert fresh.as_of_rebuild_id == 1
    assert fresh.segments[0].current_volume_no == "B"
