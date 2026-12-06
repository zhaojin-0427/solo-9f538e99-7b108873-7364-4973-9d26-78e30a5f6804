# Archive Volume Page Locator

档案拆卷重编后的页码查找服务：FastAPI + SQLite，Docker Compose 一键启动。

## 启动

```bash
docker compose up --build
```

- API 文档 / 在线调试：<http://localhost:8000/docs>
- 健康检查：`GET /health`
- 数据文件持久化在命名卷 `archive-data`（容器内 `/data/archive.sqlite3`）。
  若要保留业务数据，`docker compose down` 不会删卷；`docker compose down -v` 会清空。

本地（不装 Docker）也可以直接跑：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
ARCHIVE_DB_PATH=/tmp/archive.sqlite3 PYTHONPATH=. .venv/bin/python -m uvicorn app.main:app --reload
```

测试：`PYTHONPATH=. .venv/bin/python -m pytest tests -q`（`tests/` 会自动使用临时数据库，不碰 `/data`）。

## /docs 演示：拆卷后再并卷，凭旧卷号查页

以下请求都可以直接在 Swagger UI 里点开执行（`POST /volumes` → `POST /rebuilds` → 查询）。

1. **建两本现行卷**（`POST /volumes`，执行两次）：

   ```json
   {"volume_no": "A", "page_count": 10}
   ```
   ```json
   {"volume_no": "B", "page_count": 10}
   ```

2. **拆卷后再并卷**（`POST /rebuilds`）。把 A 拆成前后两段、与 B 交错，按指定顺序拼成新卷 C，
   C 从第 1 页起连续编号：

   ```json
   {
     "new_volume_no": "C",
     "pieces": [
       {"volume_no": "A", "start": 6, "end": 10},
       {"volume_no": "B", "start": 1, "end": 10},
       {"volume_no": "A", "start": 1, "end": 5}
     ]
   }
   ```

   输出：C 共 20 页；A 6–10 → C 1–5，B 1–10 → C 6–15，A 1–5 → C 16–20。
   整批在一个事务里提交：任何一段不合法（漏页、重页、越界、原卷已不是现行卷、新卷号被用过）
   都返回 409，原去向保持不动。

3. **凭旧卷号查页**（`GET /volumes/{volume_no}/pages?start=&end=`）：

   - `GET /volumes/A/pages?start=1&end=10` → 按原页序返回两段：
     A 1–5 在 C 16–20，A 6–10 在 C 1–5。
   - `GET /volumes/B/pages?start=1&end=10` → B 1–10 在 C 6–15。
   - 继续把 C 再拼成 D 之后，用 A/B/C 任一历史卷号查询仍可正确回溯（可跨多次重编）。
   - 响应中的 `as_of_rebuild_id` 是本次查询看到的最近一次已提交重编编号；并发重编时，
     整个响应锁定在同一时点，不会混入未提交或半批次的去向。

辅助接口：`GET /volumes`（全部卷及是否现行）、`GET /volumes/{volume_no}/history`（该卷参与过的重编）、
`GET /rebuilds/{id}`（一次重编的页段映射）。

## 规则与语义

- **卷号永不重用**：登记卷、重编新卷都占用卷号；重名返回 409。
- **原卷每页恰好分到一处**：同一原卷的页段必须无重叠、无空洞、无越界，否则整批拒绝。
- **只允许拆现行的卷**：已被重编吞并的卷不再是现行卷，不能再作为来源。
- **整批原子性**：重编在单个 `BEGIN IMMEDIATE` 事务中完成，失败回滚，原去向保留。
- **并发**：SQLite 写事务串行化；两批并发重编抢同一原卷时，先提交的一批生效，后到的一批看到
  原卷已非现行，返回 409。
- **查询一致性**：查询在单个读事务（WAL 快照）中完成，重编提交要么整批可见、要么完全不可见。

## 数据模型（SQLite）

| 表 | 用途 |
| --- | --- |
| `volumes` | 所有用过的卷号及页数 |
| `rebuilds` / `rebuild_sources` / `rebuild_pieces` | 重编批次、来源卷、每段新旧页映射（审计） |
| `lineage` | 每个历史卷每一页 → 稳定页身份 `(origin_volume_no, origin_page)` |
| `page_slots` | 稳定页身份 → 当前所在卷与页码（全库唯一，保证一页只在一处） |

查询时按 `lineage` 找到所请求页的稳定身份，再连到 `page_slots` 得到现行落点，
因此不管中间经过多少次拆并都能回溯，且结果天然按原页序排列。

## 测试

```bash
PYTHONPATH=. python3 -m pytest tests -q
```

覆盖：卷号重用、漏页/重页/越界整批拒绝、失败批次不改原去向、拆卷并卷页码从 1 编号、
旧卷号分段查询、跨多次重编回溯、子范围查询、并发抢同一原卷仅先到者生效、查询快照不受并发提交影响。

容器镜像与 Compose 配置已完成，但本次开发环境没有 Docker 守护进程，`docker compose up --build`
未在本机实际跑过；请在有 Docker 的机器上首次启动后按上面的 /docs 流程点一遍。
