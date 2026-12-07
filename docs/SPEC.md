# ceramic_studio_rank 技术契约与算法规格

## 1. 数据结构与单位契约

| 字段 | 类型与精度 | 时区 / 范围约束 | 说明 |
|---|---|---|---|
| `session_start_utc` / `session_end_utc` | ISO-8601 UTC `datetime` | 必须显式带时区偏移，`start < end` | 访客体验半开时间窗 `[start, end)` |
| `unseal_start_utc` / `unseal_end_utc` | ISO-8601 UTC `datetime` | 必须显式带时区偏移，`start < end` | 柴窑开窑冷却半开窗 `[unseal_start, unseal_end)` |
| `bench_fee_cny` / `max_bench_fee_cny` | `Decimal("0.01")` | `>= 0.00` | 拉坯机/窑位体验费（人民币元） |
| `firing_yield_rate` | `float` | `[0.0, 1.0]` | 历史出窑完整成品率 |
| `kiln_temp_stability` | `float` | `[0.0, 1.0]` | 烧成升温曲线温控稳定度 |
| `studio_rating` | `float` | `[0.0, 5.0]` | 体验客复购与导师指导评分 |
| `batch_softmax_prob` | `Decimal("0.000001")` | `[0, 1]`，批内总和 `== 1.000000` | 最大余额法量化后的批内归一化概率 |

## 2. 核心数学公式与数值容限

1. **单趟 Welford 方差归约**：
   - 增量更新：$\delta = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta / n$，$M_{2,n} = M_{2,n-1} + \delta (x_n - \mu_n)$。
   - 安全标准差：$\sigma_{\text{safe}} = \sqrt{\max(0, M_{2,n} / n) + \varepsilon}$，其中 $\varepsilon > 0$（默认 $10^{-6}$），确保常数值特征与大偏移特征均无除零或开方负值。
2. **平移 LogSumExp 与温度校准**：
   - $\text{LogSumExp}(z) = m + \ln \sum_i \exp(z_i - m)$，其中 $m = \max_i z_i$。
   - 温度校准分：$s_i = \sigma(z_i / T)$，校准温度 $T > 0$。
   - Helmholtz 自由能：$F(x) = -T \cdot \text{LogSumExp}(z / T)$；当 $F(x) > \tau_{\text{OOD}}$ 或 $\max |z_{\text{norm}}| > z_{\max}$ 时触发 `OOD_ENERGY_REJECTED`。
3. **批不变性误差容限**：
   - 对于给定基线及有效掩码 `valid_mask`，单条推理与任意填充批次对应有效槽位的 `calibrated_score` 与 `helmholtz_free_energy` 绝对误差 `< 1e-9`。
4. **Hamilton 最大余额配额**：
   - 精确配额 $q_c = \frac{w_c}{\sum_k w_k} \cdot S$，取整 $f_c = \lfloor q_c \rfloor$ 后按小数余项 $q_c - f_c$ 降序分配剩余槽位，满足 $\sum_c a_c = S$。
5. **开窑倒计时指数衰减加权**：
   - 临期增益 $\Delta_{\text{win}} = w_{\text{boost}} \cdot \exp\left(-\frac{\ln 2 \cdot \max(0, t_{\text{rem}})}{t_{1/2}}\right)$，其中 $t_{1/2} > 0$ 为半衰期（小时）。

## 3. 错误码规范

| 错误码 | 触发场景 | 处理策略 |
|---|---|---|
| `MISSING_TIMEZONE` | 时间戳未携带 `Z` 或偏移量 | 拒绝请求并返回 HTTP 400 |
| `OVER_BUDGET` / `NO_AVAILABLE_BENCH` | 工坊费用超预算或空位不足 | 隔离至 `rejected` 清单并继续处理其余候选 |
| `OOD_ENERGY_REJECTED` | Helmholtz 自由能超过阈值或特征严重偏离 | 从精排池剔除并记入 `ood_rejected` |
| `EMPTY_CANDIDATE_POOL` / `ALL_WINDOWS_CLOSED` | 候选池为空或全部开窑窗已关闭/不重叠 | 安全返回空终排单与状态码，无除零异常 |
| `STALE_POLICY_VERSION` | 策略发布/回滚携带过期版本号 | 事务回滚并返回 HTTP 409 |
| `SLATE_VERSION_CONFLICT` | 续排计划基于旧基准单，提交时会话指针已指向更新的生效终排单 | 单事务回滚，不插入新终排单，返回 HTTP 409 与 `expected/actual_slate_id`、`expected/actual_revision` |
| `BASE_SLATE_NOT_FOUND` / `SLATE_NOT_FOUND` | 指定的基准终排单不存在，或会话尚无已发出终排单 | 返回 HTTP 400 结构化错误 |
| `CONTINUATION_SESSION_MISMATCH` | 基准终排单所属会话与本次 `session_id` 不一致 | 拒绝续排并返回 HTTP 400 |
| `INVALID_CLOSURE_EVENTS` / `INVALID_CLOSURE_EVENT` | 封窑事件既非场次 id 字符串也非合法对象 | 返回 HTTP 400 |
| `IDEMPOTENCY_KEY_PAYLOAD_MISMATCH` | 同一 `idempotency_key` 被用于不同规范化条件 | 返回 HTTP 409，不覆盖原幂等记录 |
| `STAGE_GRAPH_CYCLE` | 策略阶段依赖存在有向环 | 拒绝发布并返回环节点集合 |
| `DB_PATH_NOT_WRITABLE` / `EXPORT_WRITE_FAILED` | 持久化路径不可写或父路径为普通文件 | 清理临时文件并抛结构化持久化异常 |

## 4. 终排单续排（slate continuation）契约

- **入口与基准**：续排必须绑定同一 `session_id` 的已发出终排单（`base_slate_id`；缺省时取会话指针当前单，再退化为该会话最新归档单）。请求复用 `potter_ctx_in` 校验后的同一会话条件与当前候选列表。
- **封窑撤场**：`closure_events`（或 `closed_studio_ids`、工作室记录上的封窑标记）中的 `studio_id` 必须从新单全部席位中撤下，原因码 `TEMPORARY_KILN_CLOSURE`；旧单中已不可约（超预算、零空位、OOD、开窑窗不重叠或从候选中消失）的席位同样记为空缺。
- **逐席裁定**：每个旧席位输出 `SeatVerdict.action`：`KEEP_POSITION`（仍可约且位次不变）、`IN_PLACE_FILL`（同位置替换，且与已确定邻位的技法不构成相邻同技法）、`SEGMENT_RERANK`（直接补缺会产生连屏或无安全替补，归入连续局部段做边界约束重排）、`UNFILLED`（剩余可约场次不足）。`adaptive` 为默认策略；`in_place` 为不做连屏升级的朴素原位补缺对照；`full_rerank` 复用完整管线整单重排。
- **不变量**：自适应续排输出在存在可行无连屏排布时 `adjacent_craft_collisions == 0`；所有 `KEEP_POSITION` 席位的 `final_rank` 等于其旧单位置；新单槽位数不超过旧单长度且不重复使用同一工坊；结果仍以 `FiringWindowRerankResult` 同构结构归档并绑定本次策略 `config_hash`。
- **并发换版 CAS**：`pottery_session_slate_pointer(session_id, current_slate_id, revision)` 与 `pottery_rank_slates`、`pottery_slate_idempotency`、`pottery_slate_lineage` 在同一个 `BEGIN IMMEDIATE` 事务内提交；提交前先查幂等台账，再比对指针与计划基准单/`expected_revision`，失配抛 `SlateConflictError`（HTTP 409），旧策略在排结果不得覆盖已生效新单。
- **幂等重试**：未显式提供 `idempotency_key` 时，以规范化语义描述符（归一化会话、按 `studio_id` 排序的候选、封窑集合、基准单、策略、参考时刻与多样性约束）的 SHA-256 指纹作为键；同条件重试命中台账后直接返回首次响应（`idempotent_replay=true`），不新增 `pottery_rank_slates` 行。显式键复用但指纹不同返回 `IDEMPOTENCY_KEY_PAYLOAD_MISMATCH`（HTTP 409）。
