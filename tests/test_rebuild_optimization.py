"""Regression tests for the lock-free planning + atomic commit rebuild protocol.

These cover the optimisation requested for ``POST /rebuilds``:

* verification / new-page computation happen without the SQLite write lock,
  so unrelated registrations and rebuilds keep proceeding;
* a batch that passes planning can still lose the commit-time race and must
  return 409 with the whole batch rolled back;
* a rejected batch never consumes its new volume number, and source volumes
  untouched by the winning batch stay current and rebuildable;
* Python temporary memory of a rebuild with a fixed segment count stays
  bounded as the total page count grows;
* the Swagger UI at ``/docs`` and the OpenAPI document expose the unchanged
  API used by the README demo.
"""

from __future__ import annotations

import threading
import time
import tracemalloc

import pytest
from fastapi.testclient import TestClient

from app import db as db_module
from app import service
from app.db import RebuildConflict
from app.main import app
from app.models import RebuildPieceIn, RebuildRequest


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "optimized.sqlite3")
    monkeypatch.setattr(db_module, "DB_PATH", path)
    # Schema cache is keyed by path; clear it so each temp DB is initialized.
    monkeypatch.setattr(db_module, "_initialized", set())
    return path


@pytest.fixture()
def client(db_path):
    with TestClient(app) as c:
        yield c


def _rebuild_req(new_no: str, source: str, start: int, end: int) -> RebuildRequest:
    return RebuildRequest(
        new_volume_no=new_no,
        pieces=[RebuildPieceIn(volume_no=source, start=start, end=end)],
    )


# ------------------------------------------------------- race / rollback protocol


def test_source_race_loser_409_and_target_number_stays_free(db_path):
    """Two batches compete for one current source: exactly one commits.

    The losing batch must not occupy its own target number: after the 409 the
    same target number can be registered (or used by another successful
    batch).
    """
    service.create_volume("A", 20, path=db_path)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def worker(target: str) -> None:
        barrier.wait()
        try:
            out = service.rebuild(_rebuild_req(target, "A", 1, 20), path=db_path)
            outcomes.append(("ok", out.new_volume_no))
        except RebuildConflict as exc:
            outcomes.append(("conflict", exc.status_code))

    threads = [
        threading.Thread(target=worker, args=("WIN",)),
        threading.Thread(target=worker, args=("LOSE",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(o[0] for o in outcomes) == ["conflict", "ok"], outcomes
    conflict = [o for o in outcomes if o[0] == "conflict"][0]
    assert conflict[1] == 409
    winner = [o for o in outcomes if o[0] == "ok"][0][1]
    loser_target = "LOSE" if winner == "WIN" else "WIN"

    volumes = {v.volume_no: v for v in service.list_volumes(path=db_path)}
    assert winner in volumes and volumes[winner].is_current is True
    # The rejected batch inserted nothing under its target number.
    assert loser_target not in volumes
    # And that number is immediately usable by a fresh registration.
    fresh = service.create_volume(loser_target, 3, path=db_path)
    assert fresh.volume_no == loser_target and fresh.is_current is True

    # A's pages all live in the winner.
    body = service.lookup_pages("A", 1, 20, path=db_path)
    assert {s.current_volume_no for s in body.segments} == {winner}


def test_same_target_number_race_loser_source_remains_rebuildable(db_path):
    """Two batches claim the same new number from different sources.

    The target-number loser gets 409; its own source was never touched and
    can still be queried and rebuilt into yet another volume.
    """
    service.create_volume("S1", 5, path=db_path)
    service.create_volume("S2", 5, path=db_path)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []

    def worker(source: str) -> None:
        barrier.wait()
        try:
            service.rebuild(_rebuild_req("SHARED", source, 1, 5), path=db_path)
            outcomes.append(("ok", source))
        except RebuildConflict as exc:
            outcomes.append(("conflict", f"{exc.status_code}:{source}"))

    threads = [
        threading.Thread(target=worker, args=("S1",)),
        threading.Thread(target=worker, args=("S2",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    oks = [o for o in outcomes if o[0] == "ok"]
    conflicts = [o for o in outcomes if o[0] == "conflict"]
    assert len(oks) == 1 and len(conflicts) == 1, outcomes
    assert conflicts[0][1].startswith("409:")
    winner_source = oks[0][1]
    loser_source = "S2" if winner_source == "S1" else "S1"

    # Winner's source resolved into SHARED.
    won = service.lookup_pages(winner_source, 1, 5, path=db_path)
    assert all(s.current_volume_no == "SHARED" for s in won.segments)
    # Loser's source is still a complete current volume.
    lost = service.lookup_pages(loser_source, 1, 5, path=db_path)
    assert len(lost.segments) == 1
    assert lost.segments[0].current_volume_no == loser_source
    # It can be rebuilt successfully after the lost race.
    out = service.rebuild(_rebuild_req("AFTER", loser_source, 1, 5), path=db_path)
    assert out.new_volume_no == "AFTER" and out.page_count == 5


def test_failed_batch_does_not_reserve_target_even_after_passing_plan(db_path):
    """Sequential variant: a planning-valid batch whose commit recheck fails.

    Simulate the stale-plan window directly: build the plan, then let another
    batch consume the source before the commit runs. The public ``rebuild``
    call does plan+commit back-to-back, so here we drive the two phases via
    the module helpers to prove the commit gate returns 409 and rolls back.
    """
    service.create_volume("A", 6, path=db_path)
    req = RebuildRequest(
        new_volume_no="STALE",
        pieces=[RebuildPieceIn(volume_no="A", start=1, end=6)],
    )
    layout, total = service._plan_rebuild(req, db_path)  # passes verification
    assert [p.new_start for p in layout] == [1] and total == 6

    # Another counter consumes A in the gap between planning and committing.
    service.rebuild(_rebuild_req("TAKER", "A", 1, 6), path=db_path)

    with pytest.raises(RebuildConflict) as ei:
        service._commit_rebuild(req, layout, total, db_path)
    assert ei.value.status_code == 409

    volumes = {v.volume_no for v in service.list_volumes(path=db_path)}
    assert "STALE" not in volumes  # whole batch rolled back, no number taken
    assert "TAKER" in volumes
    body = service.lookup_pages("A", 1, 6, path=db_path)
    assert {s.current_volume_no for s in body.segments} == {"TAKER"}


# ------------------------------------------------------------- concurrency liveness


def test_concurrent_registrations_succeed_while_large_rebuild_runs(db_path):
    """Other counters must not wait for a large batch's verify/compute phase.

    At API-scale sizes the whole rebuild is fast; the burst of registrations
    all succeeds well inside a generous bound, unlike the old single-writer
    transaction that held the write lock across every per-page Python row.
    """
    n_pages = 40_000
    service.create_volume("BIG", n_pages, path=db_path)
    edges = [0, 10_000, 20_000, 30_000, 40_000]
    big_req = RebuildRequest(
        new_volume_no="BIGOUT",
        pieces=[
            RebuildPieceIn(volume_no="BIG", start=edges[i] + 1, end=edges[i + 1])
            for i in range(4)
        ],
    )
    errors: list[str] = []
    reg_latencies: list[float] = []

    def big_worker() -> None:
        try:
            service.rebuild(big_req, path=db_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"big rebuild: {exc!r}")

    def register(i: int) -> None:
        t0 = time.perf_counter()
        try:
            service.create_volume(f"COUNTER{i}", 8, path=db_path)
            reg_latencies.append(time.perf_counter() - t0)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"register {i}: {exc!r}")

    big_thread = threading.Thread(target=big_worker)
    big_thread.start()
    reg_threads = [threading.Thread(target=register, args=(i,)) for i in range(8)]
    for t in reg_threads:
        t.start()
    for t in reg_threads:
        t.join(timeout=30)
    big_thread.join(timeout=60)

    assert not errors, errors
    assert len(reg_latencies) == 8
    # Generous CI-safe bound; the measured implementation is well under 1s
    # at this size even under the burst.
    assert max(reg_latencies) < 10.0, reg_latencies
    volumes = {v.volume_no for v in service.list_volumes(path=db_path)}
    assert "BIGOUT" in volumes
    assert {f"COUNTER{i}" for i in range(8)} <= volumes


# ------------------------------------------------------------------- memory bound


def test_rebuild_python_memory_has_fixed_cap_at_fixed_segment_count(db_path):
    """Trace Python allocations for K=4 segments at two very different sizes.

    The rebuild must not materialise one Python tuple per page; the traced
    peak stays at a fixed small cap and barely moves when page count grows
    4x. (The old implementation peaked at ~0.3 MiB per page.)
    """
    def run(n_pages: int, target: str) -> int:
        service.create_volume(f"M{n_pages}", n_pages, path=db_path)
        edges = [round(n_pages * i / 4) for i in range(5)]
        req = RebuildRequest(
            new_volume_no=target,
            pieces=[
                RebuildPieceIn(
                    volume_no=f"M{n_pages}",
                    start=edges[i] + 1,
                    end=edges[i + 1],
                )
                for i in range(4)
            ],
        )
        if not tracemalloc.is_tracing():
            tracemalloc.start()
        tracemalloc.reset_peak()
        service.rebuild(req, path=db_path)
        _, peak = tracemalloc.get_traced_memory()
        return peak

    peak_small = run(50_000, "O50K")
    peak_large = run(200_000, "O200K")
    tracemalloc.stop()

    cap = 8 * 1024 * 1024  # 8 MiB Python traced peak, regardless of pages
    assert peak_large < cap, f"large rebuild peak {peak_large / 1e6:.1f} MiB"
    # Growing pages 4x must not grow the Python footprint proportionally:
    # allow at most 2 MiB of additional traced peak.
    assert peak_large - peak_small < 2 * 1024 * 1024, (
        f"small={peak_small} large={peak_large}"
    )


# ----------------------------------------------------------------------- /docs demo


def test_docs_swagger_and_openapi_serve_unchanged_api(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    for path in ("/health", "/volumes", "/rebuilds",
                 "/volumes/{volume_no}/pages",
                 "/volumes/{volume_no}/history", "/rebuilds/{rebuild_id}"):
        assert path in paths

    # The documented demo payload is present in the schema example.
    rebuild_schema = schema.json()["components"]["schemas"]["RebuildRequest"]
    example = rebuild_schema.get("json_schema_extra", {}).get("example") or \
        rebuild_schema.get("example")
    assert example is not None and example["new_volume_no"] == "C"
    assert len(example["pieces"]) == 3


def test_docs_demo_flow_register_rebuild_lookup_over_http(client):
    """End-to-end run of the README /docs script through the ASGI app."""
    r = client.post("/volumes", json={"volume_no": "A", "page_count": 10})
    assert r.status_code == 201, r.text
    r = client.post("/volumes", json={"volume_no": "B", "page_count": 10})
    assert r.status_code == 201, r.text

    r = client.post("/rebuilds", json={
        "new_volume_no": "C",
        "pieces": [
            {"volume_no": "A", "start": 6, "end": 10},
            {"volume_no": "B", "start": 1, "end": 10},
            {"volume_no": "A", "start": 1, "end": 5},
        ],
    })
    assert r.status_code == 201, r.text
    assert r.json()["page_count"] == 20

    r = client.get("/volumes/A/pages", params={"start": 1, "end": 10})
    assert r.status_code == 200
    assert [s["current_volume_no"] for s in r.json()["segments"]] == ["C", "C"]
    assert r.json()["segments"][0]["current_start"] == 16
    assert r.json()["segments"][1]["current_start"] == 1

    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
