# PostgreSQL 演练台

值班演练页，两个演练主题：

- **行锁演练**（`/`）：当一个 `UPDATE` 被 PostgreSQL 行锁挂住时，从网页上找出**真实**的持锁者，
  并只解除本演练造成的这一次阻塞。
- **恢复验证**（`/recovery`）：选中误写前的命名恢复点，把物理基础备份 + WAL 归档在
  **隔离的临时实例**中重放到该点，确认备份真的能恢复，并读出当时的部署计数。

## 恢复验证（PITR 演练）

### 资产制备（随 Compose 自动完成）

`docker compose up` 时，一次性的 `backup` 服务会：

1. 对 PostgreSQL 16 集群做一次**物理基础备份**（`pg_basebackup -Fp -X stream`），
   在线库同时持续把 WAL 归档到 `walarchive` 卷；
2. 备份之后设置**两个命名恢复点**，两点的部署计数不同：
   `before_miswrite_1`（计数 100）、`before_miswrite_2`（计数 200）；
3. 在第二个恢复点之后**再提交一次更新**（计数改为 999，即“误写”），线上停在该值；
4. 切换 WAL 并等归档覆盖后写出清单 `/backup/manifest.json`
   （恢复点名、LSN、各点应有计数、段大小等）。

制备是幂等的：清单已存在就跳过。需要重置（重新备份、重设恢复点）时
`docker compose down -v` 后再 `up`。

### 验证过程（每次验证都从头开始）

值班员在 `/recovery` 页选中恢复点（可勾选“模拟缺少到达该点所需的 WAL 段”），每次验证：

1. **清理上次遗留的临时实例**（包括服务重启留下的），再从**原备份**全新复制一份数据目录；
2. 复制 WAL 归档到临时目录——真实归档只读挂载，绝不被修改；
   勾选模拟缺档时，只从**临时副本**中删除包含该恢复点记录的 WAL 段；
3. 以 `recovery_target_name=<恢复点>`、`recovery_target_action=pause` 启动隔离的临时实例
   （独立数据目录、仅临时目录 unix socket、归档关闭，不接触在线库）；
4. **确认恢复停在所选点**（`pg_is_wal_replay_paused()` 且实际重放位置与恢复点在同一 WAL 段），
   **从该实例读出演练计数**并与应有值核对，全部符合才显示**通过**，
   并列出计数与实际重放位置（`pg_last_wal_replay_lsn()`）；
5. 缺档（恢复在到达目标前结束）或超时显示**未通过**及原因，并附临时实例日志末尾；
6. 无论成败，结束后都停止并删除临时实例。

约束与安全：

- **一次只跑一项验证**（并发提交得到 409）；验证在独立线程执行，**行锁演练照常使用**；
- 验证中途若服务重启，启动时会先清理上次的临时实例（按 `postmaster.pid` +
  `/proc` 命令行双重核对，绝不误杀别的进程），重试一律从原备份重新开始；
- 恢复点名取自清单并校验字符集，防止配置注入。

## 行锁演练

- **真实数据库会话**：每轮演练在 PostgreSQL 中创建两个连接
  - 持锁会话：`BEGIN` 后执行 `SELECT ... FOR UPDATE` 锁住演练行（`idle in transaction`）；
  - 受阻更新：另一连接执行 `UPDATE lock_drill_row …`，被行锁挂住。
- **页面展示**：两端 PID、`backend_start`（会话启动时间）、事务开始时间、当前状态、
  `wait_event_type/wait_event`、`pg_blocking_pids()` 给出的**实际阻塞者**、
  双方持有的锁及阻塞关系明细表。
- **安全解除**
  - 只在「当前演练状态为 blocked，且数据库刚确认 `holder_pid ∈ pg_blocking_pids(waiter_pid)`」
    时开放按钮；
  - 提交时用**单条 SQL**（`_TERMINATE_IF_STILL_BLOCKING_SQL`）原子地复核
    「原会话仍存活（pid + backend_start + 记录中的 application_name）且仍阻塞原更新」，
    复核通过才 `pg_terminate_backend`，因此 pid 复用、会话改名、阻塞关系变化都不会误杀。
  - 页面令牌与轮次一一对应：旧页面（会话结束、服务重启、开始新一轮后）提交会被
    403/410 拒绝，绝不会关闭新会话。
- **以真实结果判定**：解锁后等待受阻连接真实执行 `COMMIT`；判定只看
  `UPDATE ... RETURNING` + `COMMIT` 的结果，并用独立连接复核行值。
  - 终止失败、命令返回成功但 `COMMIT` 未完成、或仍存在其他阻塞者时，判定为
    **未恢复**，并列出当前阻塞者。
  - 重复提交返回同一判定，不会再次终止任何会话。
- **清理**：`结束本轮演练`、开始新一轮、服务关闭都会按身份三元组终止本演练的两个会话；
  启动时清理上一进程遗留的 `lockdrill:drill:*` 会话。

## 运行（Docker Compose）

```bash
docker compose up --build
# 行锁演练:  http://localhost:8000/
# 恢复验证:  http://localhost:8000/recovery
```

`docker compose` 会启动三个服务：

| 服务 | 说明 |
| --- | --- |
| `db` | PostgreSQL 16，`archive_mode=on`，WAL 持续归档到 `walarchive` 卷 |
| `backup` | 一次性服务：物理基础备份 → 两个命名恢复点 → 误写 → 清单（幂等） |
| `web` | 演练台（内置 PostgreSQL 16 二进制，用于起隔离的临时验证实例） |

Web 服务固定单 worker，因为演练会话与页面令牌保存在进程内（会话本身在 PostgreSQL 中）。
备份卷与归档卷以**只读**方式挂载进 web；验证一律在 `/tmp/recovery-verify` 的临时副本上进行。

完全重置（重新生成备份与恢复点）：

```bash
docker compose down -v && docker compose up --build
```

## 本地运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL=postgresql://drill:drill@localhost:5432/drill
uvicorn app.main:app --port 8000
```

（恢复验证页需要 `BACKUP_DIR`/`WAL_ARCHIVE_DIR` 指向已制备的资产，否则只显示未就绪提示，
行锁演练不受影响。）

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://drill:drill@localhost:5432/drill` | 应用连接串 |
| `DRILL_SESSION_PREFIX` | `lockdrill` | 会话 `application_name` 前缀 |
| `BLOCK_CONFIRM_SECONDS` | `5` | 等待数据库确认阻塞关系的时间 |
| `RELEASE_WAIT_SECONDS` | `10` | 终止后等待受阻更新真实结束的时间 |
| `REFUSED_WAIT_SECONDS` | `2` | 未终止时等待其自行结束的时间 |
| `DRILL_TTL_SECONDS` | `1800` | 超时自动结束的演练时长 |
| `DB_CONNECT_TIMEOUT` | `5` | 连接超时（秒） |
| `BACKUP_DIR` | `/backup` | 基础备份与 `manifest.json` 所在目录 |
| `WAL_ARCHIVE_DIR` | `/walarchive` | 在线库 WAL 归档目录（只读来源） |
| `RECOVERY_WORK_DIR` | `/tmp/recovery-verify` | 临时验证实例的工作目录（固定路径，便于重启后清理） |
| `RECOVERY_PG_BIN` | `/usr/lib/postgresql/16/bin` | 临时实例使用的 PostgreSQL 16 二进制目录 |
| `RECOVERY_INSTANCE_PORT` | `54329` | 临时实例端口（仅 unix socket） |
| `RECOVERY_READY_TIMEOUT` | `60` | 等待临时实例到达恢复点的秒数 |
| `RECOVERY_VERIFY_TIMEOUT` | `150` | 单次验证的总预算秒数 |
| `RECOVERY_STOP_TIMEOUT` | `30` | 等待临时实例停止的秒数 |

> 注意：生产库上使用 `pg_terminate_backend` 需要相应权限；演练请使用专用数据库/角色。

## 测试

行锁演练测试需要真实 PostgreSQL（会创建 `lock_drill_test` 角色与数据库，请指向一次性实例）：

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost/postgres pytest -q
```

恢复验证的单元测试（LSN/段名/判定逻辑/清单/互斥/清理）无需数据库，包含在上述命令中。
端到端测试需要 compose 环境里的真实备份资产，在 web 容器内运行：

```bash
docker compose exec web env RECOVERY_E2E=1 python -m pytest tests/test_recovery.py -q
```

覆盖：真实阻塞关系、正常解锁恢复、服务重启后的旧页面、结束演练后的旧页面、
会话身份被篡改（拒绝终止且不释放锁）、终止成功但无提交结果（判未恢复）、
旧会话已消失但更新已提交（按真实结果判恢复）、重复解锁幂等；
两个恢复点逐一验证通过（计数分别为 100/200）、模拟缺档判未通过且真实归档不受影响、
遗留实例清理后重试从原备份重新开始。

## 接口

- `GET /`、`POST /drill/start`、`GET /drill/{id}`
- `POST /drill/{id}/release`、`POST /drill/{id}/end`（表单，含 `token`）
- `GET /api/state`、`GET /api/drills/{id}`、`POST /api/drills/{id}/release|end`（JSON）
- `GET /recovery`、`POST /recovery/verify`（表单，同步等待结果）
- `POST /api/recovery/verify`、`GET /api/recovery/status`（JSON，页面轮询用）
- `GET /healthz`
