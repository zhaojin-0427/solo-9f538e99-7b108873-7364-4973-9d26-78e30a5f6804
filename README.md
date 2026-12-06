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
不想点界面时，启动服务后运行 `./scripts/demo.sh` 会按同样顺序打印全部响应（含末尾的 409 冲突演示）。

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
- **重编两阶段（POST /rebuilds 优化点）**：
  1. **规划阶段（不持写锁）**：在 WAL 只读快照里核对原卷存在且仍现行、区间无漏/重/越界、
     新卷号未被使用，并按请求顺序算出每段的新页码。此阶段只做少量索引查询与段数级算术，
     别的柜台此刻仍可 `POST /volumes` 登记新卷，或提交互不相关的重编。
  2. **提交阶段（短写事务）**：`BEGIN IMMEDIATE` 取得 SQLite 唯一写锁后，把整组核对**再跑一遍**
     作为乐观并发闸门，然后在同一事务里写入 `volumes`、`rebuilds`/`rebuild_sources`/
     `rebuild_pieces`、`lineage` 与 `page_slots`，一次 `COMMIT` 共同生效。
- **竞争即 409 整批退回**：即使规划已通过，提交时若任一原卷已被另一批先消费（页位被搬走、
  不再是现行卷），或新卷号已被并发登记/重编占用，立即返回 409 并 `ROLLBACK`。
  退回的批次**从未插入新卷号**，不占号；没被别批动过的原卷仍可查、可重编；败者想用的目标号
  之后也能正常登记或用于新批次。
- **原子性**：成功时新卷、页位、重编记录一起生效；任何错误或竞争失败都整批回滚，原去向保留。
- **Python 内存固定上限**：页身份搬运全部用集合式 `INSERT ... SELECT` 在 SQLite 内完成
  （新页码由 `new_start + (current_page - source_start)` 直接算出），Python 不再按页
  `fetchall`/累积元组；登记新卷的自映射也按 4096 页分块。**页段数相同时，重编的 Python
  临时内存峰值是与总页数无关的固定小常数**（实测见下）。
- **查询一致性**：查询在单个读事务（WAL 快照）中完成，重编提交要么整批可见、要么完全不可见；
  `as_of_rebuild_id` 锁定本次响应的时点。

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

共 20 个用例。`tests/test_archive.py`（原有用例）覆盖：卷号重用、漏页/重页/越界整批拒绝、
失败批次不改原去向、拆卷并卷页码从 1 编号、旧卷号分段查询、跨多次重编回溯、子范围查询、
并发抢同一原卷仅先到者生效、查询快照不受并发提交影响。

`tests/test_rebuild_optimization.py`（本次新增）覆盖：源竞争/目标号竞争的一胜一 409 与整批
退回、败者批次不占新卷号且该号可再登记、败者未动来源卷仍可重编、提交闸门对陈旧规划的
409 回滚、大重编期间并发登记全部成功、固定段数下重编 Python 峰值内存的固定上限断言、
`/docs` 与 `/openapi.json` 可用性及 HTTP 演示全流程。

容器镜像与 Compose 配置保持可用。启动后也可以直接运行演示脚本（等价于在 `/docs` 里逐点执行）：

```bash
docker compose up --build          # 另一个终端等待 /health
./scripts/demo.sh                  # 默认 BASE=http://localhost:8000
```

## 本次优化实测（2026-12-06，本机 Python 3.11 + SQLite 3.40）

环境无 Docker CLI/守护进程，故未跑容器；用项目锁定的同一批依赖在 Python 3.11 虚拟环境中
直接运行（依赖版本与 `Dockerfile` 基础镜像 `python:3.11-slim` 同版本线），并以 Dockerfile
的原始 CMD（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）起真实 HTTP 服务验证；
`scripts/demo.sh` 端到端退出码 0。

**内存与耗时（K=4 段，`tracemalloc` 测重编调用的 Python 峰值；旧实现为优化前代码同机实测）**

| 总页数 | 旧实现 Python 峰值 | 旧实现重编耗时(含追踪开销) | 新实现 Python 峰值 | 新实现重编耗时 |
| --- | ---: | ---: | ---: | ---: |
| 100,000 | 31.1 MiB | 2.70 s | 0.007 MiB | 0.61 s |
| 300,000 | 93.5 MiB | 7.58 s | 0.008 MiB | 1.78 s |
| 1,000,000 | 312.1 MiB | 26.08 s | 0.007 MiB | 7.04 s |

新实现峰值恒定约 7–8 KiB（tracemalloc 口径，不含 SQLite C 层缓存），与总页数无关；
100 万页全逆序 4 段拼接后，用旧卷号全量查页得到 4 个精确段映射。

**并发与竞争**

- 旧实现：80 万页大重编持 `BEGIN IMMEDIATE` 横跨核对与逐页 Python 处理，期间一个并发
  `POST /volumes` 被阻塞 **8.44 s** 才完成。
- 新实现（服务层压测）：100 万页 K=4 大重编进行中，16 个并发登记全部成功；至少一个在
  无锁规划窗口内 **0.007–0.013 s** 完成；撞上万行原子提交串行窗口的尾部请求等待数秒，
  但全部在 15 s `busy_timeout` 内成功，无失败。
- 新实现（真实 HTTP，API 单卷上限 10 万页）：10 万页 K=4 重编 HTTP 耗时 **0.59 s**
  （登记 10 万页 0.76 s）；同时 12 路并发 `POST /volumes` 全部 201，延迟 min 16 ms /
  p50 791 ms / max 1061 ms。
- 竞争协议在服务层与真实 HTTP 各验证一遍：两批抢同一原卷 → 恰好一个 201、一个 409；
  两批抢同一新卷号（不同来源）→ 同样一胜一 409；败者目标号未被占用、可立即登记；
  败者未被动用的来源卷仍可查且能再重编；打开的读快照在重编提交后仍只见提交前状态。
- `/docs`（Swagger UI）与 `/openapi.json` 均 200，含全部原路径与 README 演示请求示例；
  按 README 步骤的登记→穿插重编→旧号查页 HTTP 全流程通过（10 页小批量重编往返约 7–8 ms）。
- 完整测试：`PYTHONPATH=. .venv/bin/python -m pytest tests -q` → **20 passed**。

## 待补项

- 本机没有 `docker` CLI 与 Docker 守护进程（也无 podman/nerdctl），`docker compose up
  --build` 与镜像内 healthcheck **未在本机实际执行**。已做的替代核对：`docker-compose.yml`
  YAML 结构与 `Dockerfile` 的 COPY 路径校验通过；锁定依赖在 Python 3.11 下安装成功；
  容器原始 CMD 在本机用同一 venv 跑通全部 HTTP 检查。请在有 Docker 的机器上首次启动后按
  `/docs` 流程或 `./scripts/demo.sh` 点一遍，并确认命名卷 `archive-data` 挂载与
  `/data/archive.sqlite3` 权限（镜像以 UID 1000 运行，Dockerfile 已 `chown -R 1000:1000 /data`）。
- SQLite 写事务仍全局串行：超过 API 上限（单卷 10 万页）的百万级批次，其**提交阶段**
  （集合式搬行 + 索引维护 + 提交 fsync）仍会让其他写请求排队数秒；本次优化把核对与新页码
  计算移出了写锁，这部分不再阻塞柜台。若未来有超大批次的强并发写入需求，可再评估调大
  `busy_timeout`、WAL 检查点调优或分批提交（后者会改变原子性语义，需配套补偿），
  本次按“沿用原 API + 单 SQLite 卷 + 整批原子”的约束未做这一层改动。
- 百万页压测脚本放在仓库外 `/tmp/archive-work/`（未入库）；仓库内回归测试只保留 CI 友好
  规模（20 万页内存上限断言、4 万页并发），默认 `pytest` 约 6 秒跑完。
