> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# ceramic_studio_rank — 陶艺柴窑工坊精排与釉色打散开窑时效重排

面向陶艺体验预约场景的精排、流派多样性打散与开窑倒计时重排引擎，采用 **Python 3.11 纯标准库**实现（零第三方依赖），内置 SQLite WAL 乐观锁策略台账与 `http.server.ThreadingHTTPServer` HTTP API。

## 核心能力

- **访客上下文解析与候选隔离 (`potter_ctx_in`)**：校验拉坯/柴烧/青瓷/手捏等技法偏好、体验客等级、带时区的半开 UTC 会话时间窗 `[start, end)` 与 `Decimal` 席位预算上限，自动隔离超预算、零空位与异常格式记录。
- **Welford 稳健特征归约 (`glaze_welford`)**：对烧成成品率、窑温稳定性、工坊评分执行单趟 Welford 在线均值与方差归约（`eps` 置于 `sqrt(var + eps)` 内），避免大基线偏移相消与零方差除零。
- **校准精排与自由能拒识 (`studio_fine_score`)**：采用最大平移 LogSumExp / Softmax 与 `Decimal` 最大余额概率守恒，结合温度缩放校准与 Helmholtz 自由能拒识异常场次，严格保证带掩码批推理的批不变性。
- **流派滑动窗口打散与配额守恒 (`craft_div_mixer`)**：在滑动窗口内抑制连续同技法/同釉色工坊连屏，并用最大余额（Hamilton）法按 `Decimal` 比例分配体验席位，确保分配总和精确等于目标槽位数。
- **开窑倒计时临期重排 (`firing_win_rerank`)**：以严格半开区间 `[unseal_start_utc, unseal_end_utc)` 判定开窑窗口重叠与失效，基于指数半衰期计算临期加权并安全兜底空池场景。
- **策略版本仓与审计台账 (`studio_pol_vault` / `pottery_rank_log`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁实现权重与窑口策略发布/回滚，`config_hash` 变更自动失效精排、重排与日志缓存，支持 `tempfile` + `os.replace` 原子 JSON 导出。
- **终排单封窑续排与席位裁定 (`slate_continuation`)**：从既有推荐入口（`POST /api/pottery/rank` 携带续排字段，或 `POST /api/pottery/slate/continue`）对同一预约会话续用已发出的终排单；临时封窑场次强制撤下，系统按剩余可约场次逐席裁定 `KEEP_POSITION` / `IN_PLACE_FILL` / `SEGMENT_RERANK`——原位补缺带邻位连屏守卫，无法安全补缺的席位归入局部重排段并做边界约束排序，保留游客记下的位次与临期开窑工坊的位置。会话终排单指针以 `BEGIN IMMEDIATE` 比较交换，旧策略在排结果提交时若发现新单已生效则返回 `409 SLATE_VERSION_CONFLICT` 且不写入；基于规范化条件指纹（或显式 `idempotency_key`）的幂等台账保证同条件重试取回原单、不新增终排单。

## 快速启动

### 本地 CLI 运行

```bash
cd projects/6715
PYTHONPATH=src python3 -m ceramic_studio_rank.cli demo
PYTHONPATH=src python3 -m ceramic_studio_rank.cli degraded
PYTHONPATH=src python3 -m ceramic_studio_rank.cli logs --limit 10
```

### 运行测试套件

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 启动 HTTP 服务与 Docker Compose

```bash
PYTHONPATH=src CSR_HOST=127.0.0.1 CSR_PORT=19215 python3 -m ceramic_studio_rank.server
# 或使用 Docker Compose
docker compose up --build -d
curl -s http://127.0.0.1:19215/healthz
```

## HTTP 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 健康检查、SQLite WAL 模式与当前生效策略版本/哈希 |
| `GET` | `/routes` | 可用路由清单 |
| `POST` | `/api/pottery/rank` | 执行访客工坊精排、釉色打散与开窑临期重排；请求体携带 `base_slate_id`/`closure_events` 等续排字段时自动转为终排单续排 |
| `POST` | `/api/pottery/slate/continue` | 同一预约会话续用终排单：撤下封窑场次、逐席裁定原位补缺/局部重排、幂等重试与指针乐观锁 |
| `POST` | `/api/pottery/slate/replan` | 续排路由别名 |
| `POST` | `/api/pottery/rank/continue` | 推荐入口家族下的续排路由别名 |
| `GET` | `/api/pottery/slate?slate_id=...` 或 `?session_id=...` | 按 `slate_id` 取回原终排单，或按会话取回当前生效单与指针 |
| `POST` | `/api/pottery/policy/publish` | 乐观锁发布新版本策略并广播失效下游缓存 |
| `POST` | `/api/pottery/policy/rollback` | 乐观锁回滚至历史策略版本 |
| `GET` | `/api/pottery/logs` | 查询绑定 `config_hash` 的终排单审计记录 |

### 终排单封窑续排示例

首次推荐与续排使用同一会话条件；续排请求只需在原 `session`/`studios` 之外给出基准终排单与封窑场次：

```bash
# 1) 既有推荐入口发出原始终排单
curl -s -X POST http://127.0.0.1:19215/api/pottery/rank \
  -H 'Content-Type: application/json' \
  -d '{"session": <session>, "studios": <studios>}'

# 2) 封窑后从续排入口续用（也可直接 POST /api/pottery/rank 携带同样字段）
curl -s -X POST http://127.0.0.1:19215/api/pottery/slate/continue \
  -H 'Content-Type: application/json' \
  -d '{
    "session": <session>, "studios": <studios>,
    "base_slate_id": "SLT-xxxxxxxxxxxx",
    "closure_events": [{"studio_id": "STD-JDZ-001", "reason_code": "TEMPORARY_KILN_CLOSURE"}],
    "strategy": "adaptive",
    "idempotency_key": "optional-client-dedup-key"
  }'
# 同体重试返回同一 slate_id 且 idempotent_replay=true，不新增终排单；
# 若基准单之后已有更新的生效单，提交返回 409 SLATE_VERSION_CONFLICT。
```

CLI 同样提供续排子命令（输入 JSON 形状与 HTTP 请求体一致）：

```bash
PYTHONPATH=src python3 -m ceramic_studio_rank.cli continue --input-json continue_req.json
```
