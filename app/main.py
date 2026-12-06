from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Response, status

from . import service
from .db import RebuildConflict, connection, init_db
from .models import (
    HealthOut,
    PageLookupResponse,
    RebuildOut,
    RebuildRequest,
    VolumeCreate,
    VolumeOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Archive Volume Page Locator",
    description=(
        "档案拆卷重编后的页码查找服务。\n\n"
        "馆员可把若干**现行卷**的页段按指定顺序拼成新卷（拆卷后再并卷），"
        "新卷从第 1 页重新连续编号；原卷的全部页必须恰好分到一处，卷号一经使用不得重用。"
        "查询接口接受历次使用过的任意卷号和起止页，"
        "按原页序返回该页段今天所在的现行卷号和对应页码，可跨多次重编。\n\n"
        "**并发与原子性（POST /rebuilds 两阶段）**：批次先在只读快照里完成原卷核对与"
        "各段新页码计算，此阶段不持写锁，其他柜台仍可登记新卷或提交无关重编；随后在一个 "
        "`BEGIN IMMEDIATE` 事务内重新核对并一次性写入新卷、页位与重编记录。即使规划已通过，"
        "只要某原卷已被另一批先用、或新卷号已被占用，提交时即返回 **409** 并整批回滚——"
        "退回的批次不占用新卷号，未被别批动过的原卷仍可查询、可重编。页段数固定时，"
        "重编的 Python 临时内存有固定上限，与总页数无关（页身份搬运走集合式 SQL）。\n\n"
        "**演示顺序**：`POST /volumes` 建 A、B → `POST /rebuilds` 把 A/B 的页段穿插拼成 C → "
        "`GET /volumes/{旧卷号}/pages?start=&end=` 用旧卷号 A 或 B 查页；"
        "打开本页右上角 **Try it out** 即可按下面的示例逐点执行。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def _handle_conflict(exc: RebuildConflict) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/health", response_model=HealthOut, tags=["ops"])
def health(response: Response) -> HealthOut:
    # Health must never be served from a stale cache.
    response.headers["Cache-Control"] = "no-store"
    return HealthOut(status="ok")


@app.post(
    "/volumes",
    response_model=VolumeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["volumes"],
    summary="登记一本新卷（卷号永久唯一）",
)
def create_volume(payload: VolumeCreate) -> VolumeOut:
    try:
        return service.create_volume(payload.volume_no, payload.page_count)
    except RebuildConflict as exc:
        raise _handle_conflict(exc) from exc


@app.get("/volumes", response_model=list[VolumeOut], tags=["volumes"], summary="列出全部卷")
def list_volumes() -> list[VolumeOut]:
    return service.list_volumes()


@app.post(
    "/rebuilds",
    response_model=RebuildOut,
    status_code=status.HTTP_201_CREATED,
    tags=["rebuilds"],
    summary="把若干现行卷的页段按指定顺序拼成新卷（整批原子生效）",
)
def create_rebuild(payload: RebuildRequest) -> RebuildOut:
    try:
        return service.rebuild(payload)
    except RebuildConflict as exc:
        raise _handle_conflict(exc) from exc


@app.get(
    "/volumes/{volume_no}/pages",
    response_model=PageLookupResponse,
    tags=["lookup"],
    summary="凭历史卷号和起止页查找现行卷号与页码",
)
def lookup_pages(
    volume_no: str,
    start: int = Query(ge=1, description="起始页（含）"),
    end: int = Query(ge=1, description="结束页（含），按原页序返回"),
) -> PageLookupResponse:
    try:
        return service.lookup_pages(volume_no, start, end)
    except RebuildConflict as exc:
        raise _handle_conflict(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get(
    "/volumes/{volume_no}/history",
    tags=["rebuilds"],
    summary="该卷参与过的历次重编（最近的在前）",
)
def volume_history(volume_no: str) -> list[dict]:
    return service.rebuild_history(volume_no)


@app.get("/rebuilds/{rebuild_id}", tags=["rebuilds"], summary="查看一次重编的页段映射")
def rebuild_detail(rebuild_id: int) -> dict:
    with connection() as conn:
        row = conn.execute(
            "SELECT id, new_volume_no, page_count, created_at FROM rebuilds WHERE id = ?",
            (rebuild_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"rebuild {rebuild_id} not found")
        pieces = conn.execute(
            """SELECT seq, source_volume_no, source_start, source_end, new_start, new_end
               FROM rebuild_pieces WHERE rebuild_id = ? ORDER BY seq""",
            (rebuild_id,),
        ).fetchall()
    return {
        "rebuild_id": row["id"],
        "new_volume_no": row["new_volume_no"],
        "page_count": row["page_count"],
        "created_at": row["created_at"],
        "pieces": [dict(p) for p in pieces],
    }
