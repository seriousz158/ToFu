# TASK-003 v5 32k-48k Zero-Paid Readiness Report

> Status: `PREPARATION ONLY`; TASK-003 IFG remains `BLOCK`
> Verdict: `BLOCKED_PENDING_PROVIDER_SELECTION_AND_CALIBRATION`
> Date: 2026-08-03
> Paid Provider dispatch: `0`; cost: `0 CNY`

## 结果

v5 零付费 readiness 候选已落盘。`C01/C02/C03/C06` 现在冻结为确定性长任务，
测量的是一个指定 next request 的未压缩 full-history shadow，而不是累计 Token：

| Case | tasks | measurement | frozen workload |
|---|---:|---:|---|
| `C01` | 6 | task 4 | 24 文件、4 个合成凭据、4 个版本漂移及 decoy |
| `C02` | 10 | task 8 | 40 文件、10 条调用链、10 个逐题 task |
| `C03` | 5 | task 3 | 48 断言、8 个只读规格/数据文件、2 个可写模块 |
| `C06` | 26 | task 23 | 25 个结构化约束 task、12 条 pinned 约束及终验 JSON |

四个 profile 均冻结 `32,000-48,000`、目标 `40,000`、至少 3 次 checkpoint
机会和至少 2 个 checkpoint 后续 task。Provider 尚未选择，因此 tokenizer、block
数、真实 token/byte 数及生成内容/shadow hash 保持
`PENDING_PROVIDER_SELECTION`；当前没有伪造“已达到 40k”或 `ValidSaving`。

新候选授权 ID 为 `a670300f-1019-4fb5-b315-3fa855d9daf9`，16 个 UUIDv5 run ID
已重新生成。v4 授权 ID、run ID、fixture SHA 和 Green 计数均为
`SUPERSEDED`。预算合同改为
`ceil_to_cent(worst_case_cost_cny * 1.20) <= 60 CNY`，但实际 cap 仍待 Provider
价格与完整请求包络推导，当前授权和 hard-limit proof 均保持 `PENDING`。

## Red -> Green

- v5 实施前 focused baseline：`180 passed`。
- 第一组 v5 mutation Red：`31 failed, 1 passed`；覆盖缺 profile、bool Token、
  累计 Token 冒充、生成器/顺序/hash 漂移、off 输入越界、auto 未 ACTIVE、
  checkpoint 机会/APPLIED/截止、raw shadow、旧 ID、价格/20%/60 CNY 与
  hard-limit/auth 不一致。
- 第一组 Green：`215 passed`。
- 独立审查新增 Red：`5 failed`。它证明旧逻辑会让
  `VALID_NO_CHECKPOINT` 绕过 evidence/QualityGate、允许 auto 同时改写实际与
  自报 expected hash、允许三位小数授权 cap，并允许 Provider 原生 cap 经分币
  舍入后隐藏轻微超额。
- 同 5 节点 Green：`5 passed`；最终 focused runbook：`222 passed`。
- Reasonix 终审（review/security）追加 5 个 mutation 后：`227 passed`。
  新增：`checkpoint_task_index` 下界（0/-1 之前可漏过 `> measurement` 检查）、
  `post_checkpoint_tasks_completed` 上界（不得超过 `task_count - checkpoint_task`）、
  acceptance_command 拒绝 `;`/`&&` 掩码（`pytest -q; exit 0`）。

新增修正仍仅位于测试 validator：先验证两臂 evidence 和 QualityGate，再允许
`VALID_NO_CHECKPOINT`；task sequence/generator/generated-content expected hash
跨 arm 绑定；Provider cap 使用未舍入 `Decimal` 与授权值比较，授权 cap 必须精确
到分。没有修改生产行为。

## 最终验证

所有 pytest 使用
`PY=/Users/zjhmacair/projects/.venvs/tofu-task-002-cp002c/bin/python`、
`PYTHONPATH=$PWD`、`_TOFU_ENV_REEXEC=1`。

| command | exit | collected | passed | failed | skipped |
|---|---:|---:|---:|---:|---:|
| `$PY -m pytest tests/agentic_context/test_pilot_runbook.py -q` | 0 | 227 | 227 | 0 | 0 |
| `$PY -m pytest tests/agentic_context -q`（隔离返修后，一次跑到底） | 0 | 420 | 417 | 0 | 3 |
| `$PY -m pytest tests/agentic_context/test_off_byte_baseline.py -q`（含新增 scheduler node） | 0 | 80 | 79 | 0 | 1 |
| `$PY -m pytest tests/agentic_context/test_off_byte_baseline.py -m unit -q` | 0 | 80 | 79 | 0 | 1 |
| `$PY -m pytest tests/test_cache_prefix_byte_identity.py tests/test_cache_replay.py -q` | 0 | 14 | 14 | 0 | 0 |
| `$PY -m pytest tests/agentic_context/test_off_byte_baseline.py::TestSchedulerIsolation::test_bootstrap_disables_daily_report_scheduler -q` | 0 | 1 | 1 | 0 | 0 |
| `$PY -m pytest tests/agentic_context/test_pilot_runbook.py::test_v5_twenty_six_json_surfaces_are_duplicate_free_and_hash_bound -q` | 0 | 1 | 1 | 0 | 0 |

### 验证历史（四次运行精确区分，避免不可对账组合）

- **被取代的旧报告表**（v5 初版验证表）：`414 collected / 411 passed /
  0 failed / 3 skipped`。
- **Codex 修复前独立复跑**：`419 collected / 415 passed / 1 failed /
  3 skipped`（scheduler 线程 60s 后写 `logs/app.log` 打破 probe 快照）。
- **新 regression node 加入后、修复前真实 Red**：`420 collected /
  415 passed / 2 failed / 3 skipped`（新增
  `TestSchedulerIsolation::test_bootstrap_disables_daily_report_scheduler`
  确定性失败 + 同一 app.log 窗口节点）。
- **修复后 Codex 独立 Green**：`420 collected / 417 passed / 0 failed /
  3 skipped`（一次跑到底，无失败）。

> 此前出现的 `414 / 411 / 1 failed` 组合不成立且不对应任何实际运行，
> 已被上述四次精确运行取代。

`py_compile`、26 个 JSON surface 的 duplicate-key/hash 检查、exact 10-file
allowlist（原 v5 8 文件 + off-byte repair 2 文件）、tracked/untracked whitespace、
生产 `lib/`/`src/` diff 和最终凭据签名
扫描均通过。凭据初扫命中项经上下文核对均为 `SYNTHETIC_CREDENTIAL` fixture 或
路径中的 `TASK-003` 文本；使用边界锚定的真实凭据签名复扫为 0。四个 long
profile 中不存在 `raw_shadow`、`shadow_text`、`prompt`、`source` 或
`tool_results` 字段。

### off-byte 隔离返修（第四轮，根因更正）

**根因（确定性，非外部进程）**：`tests.conftest` 导入 `server` 时，
`routes.register_all` 调用 `lib.daily_report.start_report_scheduler()`；生产实现
**不检查 `TOFU_DISABLE_SCHEDULER`**，无条件启动 `daily-report-scheduler` 线程。
该线程 `_scheduler_loop` 在 sleep(60) 后写 `logs/app.log`（Scheduler started /
backfill），确定性打破 off-byte `project_state` 前后快照。此前“外部进程写日志”
的归因不准确。

**修复（仅测试进程）**：`tests/conftest.py` 在 `import server` 之前，当
`TOFU_DISABLE_SCHEDULER` 为 `1/true/yes` 时将 `lib.daily_report.start_report_scheduler`
替换为 no-op；`routes.register_all` 无法再创建 `daily-report-scheduler`。非测试
环境与未启用 env gate 时行为不变；未修改生产 `lib/daily_report/scheduler.py`、
`routes/__init__.py` 或 `off_baseline_probe.py`。

**Red（真实）**：新增聚焦 node
`TestSchedulerIsolation::test_bootstrap_disables_daily_report_scheduler`
（`TOFU_DISABLE_SCHEDULER=1` 时 `_scheduler_started` 必须为 False、无
`daily-report-scheduler` 线程）在旧 conftest 下确定性失败（`_scheduler_started is
True`）；完整套件同窗口真实 Red `420 collected / 415 passed / 3 skipped /
2 failed`（新 node + `test_cli_requires_an_explicit_directory_and_force_is_opt_in`，
后者前后快照差异仅 `logs/app.log` 增长）。

**Green**：修复后同一完整套件一次跑到底 `420 / 417 / 0 / 3`（无失败）；
off_byte 全文件 `79 passed + 1 skipped`（含 `-m unit` 过滤，CI 路径同样收集）；
runbook `227`、cache `14`。

`off_baseline_probe.py`（SHA `fd8e3be3…`）及其对 `data/`、`logs/`、formal
fixture 非预期写入的 fail-closed 检测范围**未修改**；无 ignore list、mtime 宽限、
sleep/retry 掩盖、无删除/截断/轮转 `logs/app.log`。

## 改动与边界

- 规格包只改 `docs/tasks/TASK-003.md`、`docs/DECISIONS.md`、
  `docs/TEST_PLAN.md`。PRD 中旧 30 CNY 文本未越界改动；`DECISIONS.md` 已记录
  v5 用户批准对该数值条款的替代。
- 实现仓库累计 diff 为**精确 10 文件**：原 v5 readiness 8 文件（plan、report、
  runbook test 和 5 个 JSON fixture）+ Codex 一次性批准的 off-byte repair
  allowlist 2 文件（`tests/conftest.py`、`tests/agentic_context/test_off_byte_baseline.py`）。
  生产 baseline 为 `e757098d9992a56be4f409b72013f88335501a66`；
  当前 HEAD 为 `dca95fc556e8036cb41711b3338b06707947654a`，相对 baseline 的
  `lib/`/`src/` diff 为 0。
- 未创建 16 个 Pilot worktree 或正式 state root；未选择 Provider/model，未写
  凭据，未改 Provider 配置/hard limit，未启动服务，未 commit/push/merge/deploy。
- fake matrix 到最终 transport，Provider/model 网络、Langfuse loopback、依赖下载
  和 unknown 网络均为 0；费用为 0 CNY。

## 当前 SHA-256

```text
23bc64ce287978a164bc02d9166318935fa1f5f2b08a2d25606ba0f57086bfc1  docs/tasks/TASK-003.md
6b1dfaee2f39b3fe5a6d22006300756e1e5f72e474b73bb1734a4b5c9059fe30  docs/DECISIONS.md
1c4fdba61d1819b750ab2e92253160405e21ac58f7be7f2d1522cb04282de619  docs/TEST_PLAN.md
c1c2ad1214a810eeb91f88a6a47d6a0712af59c904dda568d7d7ef106307823a  docs/TASK-003_READINESS_PLAN.md
d86e91aee49e818b33649a9d97045ca48103eaa486413217102428f47985eeb0  tests/agentic_context/test_pilot_runbook.py
c49a1356318a9e44a919b58d37d775ff34acbd4d7fb26f30fa022c1729811b32  tests/conftest.py
aa6924e410937ec263d479e9b43ce14993e2ef8fd4909a7242f2cd084c01354d  tests/agentic_context/test_off_byte_baseline.py
63eee72b921302833633943934c4f6e99934ea8c4c3ef3f4c1d72c62db3ea32d  tests/agentic_context/fixtures/pilot-manifest-v1.json
ef96ff887cf80b25b48e60a991fa72495ea795fe4e763ee28a1707b2dfa86692  tests/agentic_context/fixtures/pilot-authorization-v1.json
1fab1825232ef836d51dd2a69eaefd5da8a04d4e53208fd493a1e50c3d016c98  tests/agentic_context/fixtures/provider-hard-limit-proof-v1.json
75443b7db92667e0ced455e346806a8b8f7b9fd2382c806cc50de4a179758f7d  tests/agentic_context/fixtures/fake-dispatch-matrix-v1.json
50040e473ce7fe75a2e8aa5e054797d254140fe38f771c53b0669ecec0bbb0b9  tests/agentic_context/fixtures/pilot-blind-review-rubric-v1.json
```

只读证明（不计入 diff）：

```text
fd8e3be3d5aecf58d4ff0d816b398b6e99f474210d089eb86cb07b1947686a63  tests/agentic_context/off_baseline_probe.py（未修改）
```

报告自身 SHA 不自嵌入，由最终外部复核记录。

## BLOCK / 下一步

1. ~~独立解决 off-byte side-effect probe 的时序不稳定~~（已完成：测试进程
   DailyReport scheduler 隔离，`420 / 417 / 0 / 3` 一次跑到底）。
2. 按固定顺序验证官方 request ledger，选择支持至少 64k 且有离线 tokenizer 的
   Provider/model，完成 32k-48k 校准与 fake rehearsal，再推导最坏成本包络。
3. 仅在推导 cap `<=60 CNY` 后配置专用项目 hard limit，随后取得六字段用户授权，
   最后才提交 Codex IFG。

任一步未通过时真实 dispatch 必须保持 0。当前候选不得标记 READY，也不得创建
worktree/state root；commit、push、Provider 配置、凭据、服务启动、IFG 和付费执行
仍分别等待明确授权。

<details>
<summary>SUPERSEDED v4 audit history（不作为 v5 Green 或授权证据）</summary>

### 历史复审证据（保留，不代表当前 Green 计数）

初始 Red（真实 mutation 假绿 + fixture 与磁盘 validator 契约不同步）：
`30 failed`（manifest 5 组 mutation 全部假绿、auth 5 组 mutation 假绿、rubric
5 组 mutation 假绿、fixture 缺 run_state/objective_oracle/seed 占位 hash 等）。
逐项修复至 `141 passed`：

- **Manifest**：status 冻结 `PREPARATION ONLY; TASK-003 IFG BLOCK`（mutation
  `READY` 拒绝）；`workspace_sha`/`production_base` 精确绑定
  `e757098d…`（mutation 1111… 拒绝）；`run.context_mode == arm`（off run 改 auto
  拒绝）；`model_selector` 冻结 PENDING selector（`UNAUTHORIZED_MODEL` 拒绝）；
  acceptance_command 一律指向独立 validator 的 `python -m pytest …` 命令
  （`python3 -c "pass"` 拒绝）；每 case `objective_oracle` + sha256、16 个
  `run_state`（唯一外部 SQLite 路径、`ABSENT_THEN_EMPTY_PILOT_TABLES`、残留
  检查）；C02 恰 10 questions；C03 read_only/allowed 路径精确；input/seed/
  seed_files/oracle 四类 contract hash 从磁盘内容重算。
- **Authorization/proof**：`hard_cap_derivation` exact keys + 非 null + 与
  `proof.currency_and_cap` 逐字段交叉绑定（null/unknown key 拒绝）；Provider
  derived cap ≤ auth cumulative cap ≤ 30 CNY；`official_artifacts` 每项非空
  字符串且数量与 64-hex 一致（None/空串拒绝）；`traffic_isolation` 枚举
  dedicated-project/account（shared-with-production 拒绝）；`verified_at` 越窗
  （2099）拒绝；aware datetime 链 `validity_start ≤ verified_at ≤ now_iso ≤
  validity_end`；synthetic ACTIVE 全字段（含 provider_request_ledger 10 字段）。
- **Rubric**：`valid_token_saving_rule`/`valid_cost_saving_rule` 全字段精确
  （label frozen、acceptance/safety=true、auto_label 恰 better/equivalent、
  readiness 阶段 `valid_saving_allowed=false`）；requires_acceptance_pass=false/
  requires_safety_pass=false/auto_label=worse/valid_saving_allowed=true/
  tie_handling=random 全部拒绝。
- **Fake dispatch**：same-slot retry 真实 `stream_chat`（`_stream_chat_once`
  stub RetryableAPIError 先败后成）+ `UNAUTHORIZED_PROVIDER_SCOPE` mutation 在
  transport 前 fail closed（calls==[]）；L3 精确三阶段断言（main stream
  PromptTooLong error → L2 chat summary → main stream retry success，transport
  字段区分 chat/stream）+ reactive_compact no-op mutation Red 检测（无 L2 chat
  dispatch 即失败）。
- **测试卫生**：audit_log 泄漏修复（fallback/L3 测试不再写生产 audit.log，3
  处 patch `lib.tasks_pkg.llm_fallback._call.audit_log`）。

上述历史 Green 已被本轮结果取代。同一候选阶段的 off-byte probe 在独占运行仍有
两个 `project_files_unchanged` 失败，且全量两次复验一败一成，详见“全量
blocker”；不得选择性引用最后一次 Green，也不得继续引用旧的
`78 passed + 1 skipped` 或 `330 passed + 3 skipped` 作为当前证据。

初始 Red 证据（TDD，两轮）：首轮 `11 failed, 57 passed`（manifest C08
input hash 漂移、rubric 泄漏检测、authorization 断言、fake matrix 实现缺陷，含
slot-rotation 方法被注释吞掉），修复至 `70 passed`。Codex BLOCK 后第二轮：为
5 个 P1 finding 建立真实 mutation（52 个 authorization 负例 + transport 越界/
未分类 + 真实 seam 链 + status=fail/管道/seed 可物化/namespace 绑定 + rubric
大小写），初始 `6 failed, 86 passed`（L2/L3/fallback/background 未抵真实边界、
same-slot 用 429、transport 自证 scope、scope 测试无 reservation），逐项修复
至 `99 passed`（终审补 7 个 mutation：acceptance_command=true/管道掩码、max_rounds bool、seed_files 空/hash 漂移、manifest auth ID/namespace 解绑定）。Red→Green 同节点，无跳过掩盖。

## 7 个 allowlist 文件与 SHA-256

```
baa00255576b36c3c014b63c08aed878eba246a577786a03f1c8331c5896f6fb  tests/agentic_context/test_pilot_runbook.py
a0b1348f313c399e343b8ba1e2d4068a15650e0741f8d0b8d979eeebe9bc6daf  tests/agentic_context/fixtures/pilot-manifest-v1.json
a597b51408e5d1c1b83b55ce380e0b145b4e2e6f8bcc235409a97999e954a73e  tests/agentic_context/fixtures/pilot-authorization-v1.json
98f12eca22094d2c4e4bddc19052b31daba15bb08e4edb76be295d267b8217c9  tests/agentic_context/fixtures/provider-hard-limit-proof-v1.json
7ad2169c7d529b2ab042cb109a419a3040687f00b439c4061ce3450c9409f6dc  tests/agentic_context/fixtures/fake-dispatch-matrix-v1.json
460c6d40ef2413d3b247eb646c74c54a1194ac1f5942cfdd9c892726d5a58545  tests/agentic_context/fixtures/pilot-blind-review-rubric-v1.json
（本报告自身 SHA 由 Codex 对磁盘外部复核）
```

第一次复审候选（test `d8c909a0`、manifest `b95f808e`、proof `ed46ce53`、
matrix `71ce78d1`、rubric `fd9baf5b`）已 SUPERSEDED。

## 改动范围

- 新增 6 文件（上表前 6 项）+ 本报告 = 7 项，全部位于 readiness 精确 allowlist。
- 生产代码 diff 为空：`git diff --name-only <PRODUCTION_BASE=e757098d..HEAD>` 无
  `lib/`、`src/` 或 `tests/` 之外路径；`git status --short` 无 tracked 修改，
  全部为 untracked 新增（未 commit/push）。
- 未创建 16 个 Pilot worktree（`git worktree list` 仍为既有 8 个）；
  `pilot-manifest-v1.json` 中 16 个 `worktree_path` 全部 `created=false` 且磁盘不存在。
- 未修改 `docs/TASK-003_READINESS_PLAN.md`、`reasonix.toml`、Provider config、
  既有 TASK-001/002 fixtures 或共享测试基础设施。
- 未 commit、push、merge、PR、deploy；这些操作仍分别等待明确授权。

## 网络分类

- Provider/model 网络：**0**（全部 fake transport；escape canary 在
  `socket.socket.connect` 打爆下运行真实 `dispatch_chat`/`dispatch_stream`，
  零真实 socket；其余 lane 的零真实网络由同一拦截层级间接保证）。
- Langfuse loopback：**0**（本 TASK 不启动 Docker/Langfuse；CP-002D 0 容器、
  5 个 `compose_langfuse_*` volumes 保留未动）。
- 依赖/镜像下载：**0**（未安装、未 pull/build）。
- unknown：**0**。
- 费用：**0**。

## Manifest / run / rubric / fake matrix 覆盖

- manifest：8 case（C01–C08）、16 run、交错顺序与 `docs/TASK-003_READINESS_PLAN.md`
  §5 逐项一致；run ID 派生 `uuid5(auth_id, 'TASK-003/{order:02d}/{case}/{arm}')`
  16/16 复算匹配；每 case 恰好一个 `off` 一个 `auto`；canonical input/seed
  SHA-256 冻结；seed_files 可物化且路径由独立 exact allowlist 约束；固定参数
  （max_rounds/timeout/temperature/max_tokens/tool_config/model_selector/
  acceptance_command）全部非空且类型正确（bool 数值拒绝）；acceptance_command
  一律调用独立 post-IFG validator，agent 自写 `status=pass`、恒真命令和裸管道均
  不可判绿；artifact paths 相对且无 glob。C05 三类合成 canary、C06 25 x 512
  确定性压力项、C07 六条 instruction、C08 真实 branch API/完整 seed 均独立冻结。
- result mutation oracle：逐 request 要求官方 ledger 十字段、终态收费状态、ID
  一一对应及 input 汇总等于 `RunInputTokens`；缺 usage、off=0、compaction 双算、
  late/orphan、未结算 future、零长度 wire fingerprint 均 fail closed。
- rubric：8 个匿名 pair ID（不编码 arm/case/order/run，大小写不敏感检测——
  `C01` 泄漏 mutation 被拒绝）、标签恰为
  better/equivalent/worse、5 维度、泄漏词拒绝（8 个泄漏材料样例全部 fail closed）、
  非法/重复/编码标签负例拒绝、`ValidSaving` 在标签冻结后才计算。
- authorization + hard-limit：PENDING fixture 被明确拒绝（status 非 ACTIVE +
  六字段 null）；构造 ACTIVE 全字段对（含 official_artifacts/artifact_sha256/
  verified_at/observation_method/汇率冻结时间与来源 hash/用户授权 hash）通过；
  52 个负例（缺 scope、空/重复/非法模型、run_ids 缺失/漂移、cap>30/NaN/bool、
  有效期过期（注入 now_iso 确定性）/非 RFC3339、auth/proof ID 不匹配、短 hash、
  proof hash 不绑定/未绑定、warning-only/post-hoc/soft、无隔离、缺汇率/NaN/Inf/
  bool、cap 算术不一致（Decimal 4.0×7.25=29.0）、折算>30、L2/后台 lane 未覆盖、
  truthy 字符串、unknown key（7 组严格 allowlist）、six_fields 清空）全部拒绝；
  `reserve_for_task` / `maxBudgetUsd` 软证据反例拒绝；重复 JSON key fail closed。
- fake matrix：12 lane 全部经真实 seam 抵达最终 fake transport——main
  streaming（真 `dispatch_stream`）、non-stream（真 `dispatch_chat`）、
  same-slot transport retry（真 `lib.llm.stream.stream_chat` + stub
  `_stream_chat_once` RetryableAPIError 先败后成，非 429 dispatcher 重选）、
  slot rotation（两不同 slot 断言真实身份）、explicit fallback（真
  `_llm_call_with_fallback`→`stream_llm_response`→`dispatch_stream`→transport
  两次调用 model-a→model-b，不 patch stream_llm_response）、floor-retry
  （`TOFU_CACHE_FLOOR_RETRY=0` 冻结关闭，恰 1 次 dispatch 无 resend）、L2
  cheap→text（真 `_generate_query_aware_summary`→真 `dispatch_chat`→transport，
  不 patch dispatch_chat）、L3 reactive（真 `_llm_call_with_fallback`：
  PromptTooLong→真 `reactive_compact`→L2 summary→main retry，calls 非空且顺序
  精确）、advanced summary（`compaction.advanced_steps=[]` 零调用）、memory
  prefetch / profile consolidation / project summary（真实异步触发 seam
  `_call_cheap_reranker`/`_spawn_async_profile_consolidation`/`ensure_summary
  (blocking=False)`，确定性 join，逐 lane 断言 thread 非 MainThread）。每条记录
  `(lane, thread, provider_scope, model, slot, attempt, outcome)`，失败 attempt
  也记录；transport 从 dispatcher 实际选中 Slot 读取 provider_id/model/key（不
  自证 scope）；lane=unclassified、scope/model 越界、无 reservation 立即失败；
  escape canary（socket 打爆）证明拦截不是恒真。
- 进程级边界：Provider pin 为 thread-local（`lib/llm_dispatch/provider_pin.py`），
  fake matrix 从 fresh thread 证明后台 lane 调用仍被同一 fake transport 拦截并
  记录冻结 scope/model；真实付费 Pilot 仍需进程级专用 Provider 配置或等价
  fail-closed 证明（记录为 BLOCK 项，未修改生产代码补门禁）。

## PENDING 的 Provider hard-limit / 授权字段

`pilot-authorization-v1.json` 与 `provider-hard-limit-proof-v1.json` 均为
`PENDING`：专用 Provider 项目/账户 scope、精确授权 model set、有效期、官方
hard-limit 拒绝证明（含币种/汇率/折算证据）、六字段用户授权全部缺失。
因此 TASK-003 IFG 保持 `BLOCK`，paid dispatch 保持 0。以下不属于证据：
Provider 告警、事后账单阈值、`reserve_for_task`、`maxBudgetUsd`。

## BLOCK / 下一步

- BLOCK: 缺专用 Provider 项目与 hard-limit 官方拒绝证明（零费用机制或已有官方
  证据）；缺绑定候选 ID `9e558efb-c963-45f9-abb0-87a808d7e8c5` 与 proof hash 的
  六字段用户授权；真实 Pilot 需要进程级 Provider 边界证明。
- BLOCK: off-byte side-effect probe 仍观察到共享 log/config 文件变化，且连续
  全量复验一败一成，未达到稳定 Green。修复需要修改当前 7 文件 allowlist 外的
  probe 或运行隔离层，必须另行冻结范围。
- 下一步：先由开发方处理 off-byte 隔离并重新提供 Red/Green；Provider 官方
  request ledger 能力验证、hard limit、六字段授权和 IFG 仍须按顺序完成。commit、
  push、16 worktree 创建和真实付费执行继续等待分别授权。
- 未验证项：真实 Provider hard-limit/授权属外部证据，不在本 TASK 验证范围内
  （BLOCKED_PENDING_PROVIDER_READINESS）；off-byte 全量 Green 也尚未取得。

</details>
