---
name: opencode-tdd
version: 1.7.6
display_name: OpenCode 会话巡检与中断恢复
display_name_en: OpenCode Session Patrol & Recovery
description_zh: "巡检本地与远程 opencode 会话，自动恢复执行中断的任务，并可由主节点向工作节点分派任务；遇 429/限流按供应商规则用当前模型原地恢复或换回退链模型恢复；从 git 提交读新需求（intake），由角色会话拆分/写用例后自动转成派发任务。"
description_en: "Patrol local & remote opencode sessions and auto-recover interrupted tasks, and dispatch tasks from the main node to worker nodes; on 429/rate-limit, recover per-vendor rules either in-place or by switching to a fallback-chain model."
description: 巡检本地/远程 opencode 会话并恢复中断任务，并可由主节点向工作节点分派任务。触发词：巡检、会话巡检、opencode 巡检、恢复中断、断点续做、中断恢复、429 恢复、限流恢复、换模型恢复、fallback 恢复、本地 opencode、远程 opencode、patrol、recover、派发、任务分发、push。
agent_created: true
usageExamples:
  - "巡检一下本地和远程的 opencode 会话，把中断的任务恢复起来"
  - "只读看看现在有哪些会话卡住/失败了（--inspect），别动它们"
  - "演练一遍恢复流程，不实际执行（--resume --dry-run --explain）"
  - "429 限流的会话：axonhub 用当前模型原地恢复，sensenova 换回退链模型恢复"
  - "把最近 24 小时失败的会话按供应商规则恢复一轮"
  - "查一下当前哪些模型在冷却（--cooldowns）"
---

# OpenCode 会话巡检与中断恢复 — opencode-tdd

> 演进与拍板记录见 `references/changelog.md`；恢复协议与 429 供应商规则详解见 `references/recovery-protocol.md`。正文只保留当前生效指令。

## 定位

一个**独立的巡检恢复 skill**：面向 opencode 客户端/服务器架构，巡检**本地**（本机 SQLite / 本机 HTTP 服务端）与**远程**（远端 opencode 服务端）的会话，识别**运行中 / 已完成 / 中断 / 失败 / 半途停下**，并**恢复执行中断的任务**。

- **不依赖任何项目账本 / TDD 流程**：只认 opencode 会话本身的状态与消息体错误。
- **只读优先**：`--inspect` / `--resume --dry-run` 全程只读；只有 `--resume` / `--patrol` 会真正发送续做指令。
- **429 按供应商定制**：遇 429/限流/日限额，按 `vendor_rules[providerID]` 决定「**当前模型原地恢复**」还是「**换回退链模型恢复**」，并写入冷却账本。

## 能力一览

| 能力 | 命令 | 说明 |
|---|---|---|
| 首次初始化 | `--init [--install-mode shared\|project]` | 生成本机配置（共用/项目级），并给出下一步指引 |
| 自动化任务规格 | `--print-automation [--role X] [--schedule cron] [--automation-mode patrol/push/both]` | 输出每角色一条 automation 任务 spec（mode=both 先恢复再派发；交给 `tools.automation.create`） |
| 角色与范围 | `--roles` | 查看研发负责人 / 测试负责人及其范围 |
| workbuddy 任务 | 自动（`--inspect` / `--patrol` 内置） | 自动发现 `.workbuddy/tasks.json` 账本并把任务与 opencode 会话关联 |
| 仅 workbuddy | `--patrol --workbuddy` / `--no-workbuddy` | 只处理（或关闭）workbuddy 任务关联会话 |
| 只读巡检 | `--inspect [--json]` | 枚举全部节点会话并分类统计，不改任何状态 |
| 恢复演练 | `--resume --dry-run --explain` | 打印「将恢复谁、为什么、怎么恢复」，不发指令 |
| 实际恢复 | `--resume` / `--patrol [--role X]` | 对中断/失败/半途停下会话执行恢复（可按角色范围过滤） |
| 配置自检 | `--check-config` | 节点可达性 / 本地 DB / 供应商规则自检 |
| 冷却账本 | `--cooldowns [--clear-cooldowns]` | 查看/清理模型冷却 |
| 清恢复日志 | `--reset-journal` | 解除防重复派生守卫（允许对已派生会话再处置） |
| 任务分发 | `--push` | 进入派发模式（主节点→工作节点任务分发） |
| 单任务文件 | `--push-file <path>` | 只派发单任务文件（可选；缺省用账本 tasks.json） |
| git 同步模式 | `--push-sync {none,pull,commit,both}` | git 同步模式：none/pull/commit/both（默认 both：先 pull 再 commit） |
| 账本目录 | `--task-dir <dir>` | 任务账本目录（默认 docs/tdd） |
| 拆解导入 | `--decompose <spec.json>` | 从 JSON 规格导入任务（LLM 拆解产物，可带 `depends_on`） |
| 需求 intake | 自动（`--push` 内嵌，`requirement_source.enabled`） | git 提交读新需求 → 建 intake 任务 → 产物导入派生任务（见「需求 intake」节） |
| 自我完善 | `--self-improve [--report-file <path>]` | 基于运行日志生成自我完善报告（只读，不改配置） |
| 技能自升级 | `--self-upgrade` | 手动检查技能仓库是否有新版本并自动 `--ff-only` 升级（不受间隔节流） |
| 跳过自升级 | `--no-self-upgrade-check` | 本次调用跳过「调用即检查新版本」（默认每次调用自动检查） |

## 任务账本（docs/tdd/tasks.json）

`--push` 派发模式读写的共享任务账本，位于 git 仓库内的 `docs/tdd/tasks.json`（目录由 `--task-dir` / `cfg.task_dir` 指定，默认 `docs/tdd`）。研发负责人（`dev_lead`，管 local/iwntrue）与测试负责人（`test_lead`，管 etotem/189/248/204）共用同一文件，任务状态可交互。

**`--push` 执行顺序（10 步）：**
1. 定位账本目录（`--task-dir` > `cfg.task_dir` > `docs/tdd`）
2. `git pull`（`--push-sync pull/both`，失败仅告警）
3. 加载任务账本
3.5 需求 intake（`requirement_source.enabled` 且 `--role` 且非 `--push-file`）
4. 取 `--role` 过滤后的 `pending` 任务
5. **先收结果**：`dispatched` 任务 → `get_session` 查 `outcome` → `record_worker_done`（`succeeded/completed→done`，其余→`failed`；`failed` 熔断未到回 `pending`）
5.5 **前置 patrol（新）**：在分派新任务前，执行一次完整的会话检查与恢复（`Patroller.run()`）——检查已分派任务完成情况，恢复节点所有中断会话（`interrupted` / `midwork` / `failed`），释放并发位，避免新任务被派发到已满载节点导致并发超过阈值。`--dry-run` 时跳过前置 patrol。
6. 枚举候选节点 running 会话，计算 `free_slots`
7. 循环 `pick_node`：`create_session` + `send_prompt` 分派 → `new_dispatch` 登记 → `transition(dispatched)`
8. `save_tasks`（`--dry-run` 跳过）
9. `git commit`（`--push-sync commit/both`）
10. 打印摘要

### 临时分支与工作树规范（研发/测试负责人强制）

研发负责人（`dev_lead`）与测试负责人（`test_lead`）派发任务时，工作节点必须遵守以下规范：

1. **任务必须在临时分支内执行**，分支名建议 `task/<task_id>` 或 `task/<issue_number>`；
2. **完成后将临时分支合并到主分支**（main/master/develop，以仓库实际为准）并提交；
3. **验证（运行测试/编译/检查）必须在主分支上进行**；
4. **验证通过后，删除临时分支与关联的工作树（worktree）**，保持仓库干净。

该规范已写入 `--push` 的 worker 契约前言（`[opencode-tdd 派发契约]`），每次派发任务时自动附在指令末尾。可通过 `push_worker_preamble=false` 关闭前言（只发原 prompt）。

### 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 任务唯一标识 |
| `title` | string | 任务标题 |
| `prompt` | string | 派发给工作节点的续做指令 |
| `workdir` | string | 工作节点执行目录 |
| `agent` | string | 指定 subagent（如 `build` / `plan` / `test`） |
| `model` | string | 指定模型（`providerID/modelID` 或裸 `modelID`） |
| `stage` | string | TDD 阶段（GREEN / YELLOW / IMPL / RED 等），供 `--role` 按 `workbuddy_stages` 过滤 |
| `owner_role` | string | 归属角色（`dev_lead` / `test_lead`），`--role` 按此过滤 |
| `status` | string | 见下方状态机 |
| `dispatches` | array | **派发记录**（Orca Dispatch）：每次派发一条 `{dispatch_id, task_id, node, session_id, attempt, status, worker_done, created_at}`。完成报告按 `dispatch_id` 幂等落定 |
| `worker_done` | object | 终局报告（恰好一次）：`{dispatch_id, task_id, outcome, summary, files_modified, at}`；`outcome` = `succeeded/completed`（干完，结果不佳也写进 `summary`）或 `failed`（没能干完，可重试） |
| `attempts` | int | 已派发次数（熔断计数：`push_max_attempts` 内可重排队） |
| `dispatch_seq` | int | 派发自增序号（`dispatch_id` = `<task_id>#<seq>`） |
| `gate` | object | 决策门（跨角色接力）：`{question, options, resolution, resolved_by, resolved_at}`；未决议时任务 `blocked` |
| `note` | string | 无唤醒进度备注（≤500 字符，`task-update --note` 的借用法） |
| `last_error` | string | 最近一次派发/收结果错误摘要 |
| `verify` | object | **内容级验证条件**（可选）：`{assert_contains: [...], assert_absent: [...]}`；收结果时经 HTTP 读会话消息校验 |
| `verification` | object | 验证结果（succeeded 且带 `verify` 时写入）：`{ok, details, at}` |
| `depends_on` | array | 任务依赖（可选）：`["T1", ...]`；`push_dependency_gating=true` 时未满足依赖的 `pending` 不派发 |
| `kind` | string | 任务类别（可选）：`intake` = 需求 intake 任务（产物收结果时导入派生任务）；缺省为普通派发任务 |
| `intake` | object | intake 元数据：`{commit, short, msg, files, role, artifact, dir, processed_subdir}` |
| `run_id` | string | 需求追溯（intake 派生的任务打 `run_id=REQ-<short>`，等价 Orca 的 Run 命名空间，一个需求的产物可整组管理） |
| `dispatch_node` | string | 当前派发到的工作节点名（顶层冗余，兼容旧账本） |
| `dispatch_session` | string | 当前派发创建的 opencode 会话 id（顶层冗余，兼容旧账本） |
| `dispatched_at` | string | 当前派发时间（ISO 8601） |
| `result` | string | 结果摘要（done/failed 时填写） |

### 状态机

```
pending → dispatched → done/failed          # 常规派发→终态
pending → failed（派发前取消）
dispatched → pending（失败回 ready，熔断未到，可配）
failed → pending（熔断未到，重排队）
pending / dispatched → blocked → pending / dispatched   # 决策门
```

- **pending**：待派发。`--push` 负载均衡到最空节点（空闲位 = `concurrency_limit` − 运行中会话数），经工作节点 HTTP API `create_session` + `send_prompt` 直接建会话分派，不访问工作节点文件系统。
- **dispatched**：已派发，等待结果。每轮同时用 `get_session` 收结果，经 `record_worker_done` 按 `dispatch_id` 幂等落定（stale 重试或另一位 master 先落定都不会重复计数或覆盖已有终局报告）。
- **done / failed**：终态。`worker_done.outcome` 区分「干完（结果不佳也算 done，问题写进 `summary`）」与「没能干完（failed，可重排队）」；`result` 字段记录结果摘要。
- **blocked**：任务被决策门挂起（`gate` 未决议），跨角色接力时由对端角色决议后解除。

> 无 `running` 状态——派发即进入 `dispatched`，不重复派发。
> `push_requeue_on_failed=true`（**默认**）时，`failed`（没能干完）任务在 `attempts < push_max_attempts` 内回 `pending` 下一轮重派；达到上限则保持终态 `failed`（熔断）。设 `false` 则失败即终态（不重试）。

## workbuddy 任务联动（自动发现，零配置）

巡检对象除了 opencode 节点会话，还包括 **workbuddy 任务账本**（tdd-orchestrator 系列项目的 `<项目>/.workbuddy/tasks.json`）。账本里每条任务带 `session`（opencode 会话 id），据此把「任务（tdd_key / 阶段 / 项目）」与「会话」关联：

- **自动发现**：用 opencode 会话自带的 `location.directory` 向上最多 `session_dir_up_levels`（默认 2）级反查 `<项目>/.workbuddy/tasks.json`；另可用 `workbuddy.discover_roots` 显式指定扫描根（限深、限数量，跳过 `node_modules`/`.git`/`tmp` 等重目录）。项目自定义 `workbuddy_dir`（读 `<项目>/.tdd/config.json`）也支持。
- **巡检展示**：`--inspect` 额外输出 workbuddy 账本摘要（账本数 / 任务数 / 在飞数 / 关联会话数），并给每个会话标注所属任务（`task_id`、`tdd_key`、`tdd_stage`、`status`、`project`）；`--inspect --json` 含 `workbuddy` 段（含 `unresolved_tasks`：在飞但会话未被巡检枚举到的任务，可能被 `--limit` 截断或属其它节点）。
- **恢复**：任务关联会话走与普通会话相同的分类/恢复流程，但——
  - **续做指令带任务上下文**（`workbuddy 任务：<task_id> · <tdd_key> · <stage> · 项目 <project>`），让模型知道自己在做哪张卡。
  - **已收口任务跳过**：任务 `status` 为 `done`/`superseded`/`canceled` 等终态时，其会话不再恢复（避免对历史会话制造噪音）；`--force` 可覆盖。
  - `--workbuddy` 只处理任务关联会话；`--no-workbuddy` 关闭发现（回退为纯 opencode 会话巡检）。
- **只读纪律**：只读 `tasks.json` / `.tdd/config.json`，绝不写账本、不派发任务；恢复仍通过 opencode API 发续做指令。

```bash
python patrol.py --inspect                      # 末尾多一段「◆ workbuddy 任务账本」
python patrol.py --inspect --json               # 机器消费：nodes[].sessions[].workbuddy + workbuddy 段
python patrol.py --resume --dry-run --workbuddy # 只看 workbuddy 任务关联会话会怎么恢复
python patrol.py --patrol --role test_lead      # 按角色范围（可用 workbuddy_stages 分区）
```

## 首次使用：初始化 → 创建 automation 任务（双角色）

**技能的使用方式就是在 opencode 内用 automation 建定时巡检任务**：任务角色分 **研发负责人（`dev_lead`）** 与 **测试负责人（`test_lead`）**，各一条 cron 任务，按角色范围分别巡检恢复。首次使用先做技能初始化；技能可**装为共用（全局）**或**项目自己用**。

```bash
cd <skill>/scripts

# 1) 首次初始化（二选一）
python patrol.py --init                                          # 共用（全局）：~/.config/opencode-tdd/config.json
python patrol.py --init --install-mode project --project <项目目录>  # 项目自己用：<项目>/.opencode-tdd/config.json

# 2) 核对配置与角色范围
python patrol.py --check-config
python patrol.py --roles

# 3) 生成 automation 任务规格（每角色一条）
python patrol.py --print-automation                              # 共用安装
python patrol.py --print-automation --project <项目目录>           # 项目级安装
```

把 `--print-automation` 输出的每个 spec 交给 opencode 的 automation 工具：

```python
# 在 opencode 会话内（Code Mode）
tools.automation.create(spec)   # spec 即上一步 JSON 数组中的一项
```

🔴 **CHECKPOINT**：先逐条核对 spec 的 `name`、`trigger.cron`、`action.command`（含 `--role`、`--project`），确认两个角色范围互斥后，再调用 `tools.automation.create`；不要批量创建未经确认的任务。若工具调用失败，保留 spec 文本由用户手工创建，不要自行改写命令。

生成的 spec 形如（`--schedule` 可覆盖 cron，默认每 2 小时）：

```json
{
  "name": "opencode-tdd:dev_lead（研发负责人）",
  "trigger": {"type": "cron", "cron": "0 */2 * * *"},
  "action": {"type": "shell", "command": "python \"<skill>/scripts/patrol.py\" --patrol --role dev_lead"},
  "timeout": "10 minutes"
}
```

- **两个角色必须先分区**（`roles.<role>.scope` 的 `nodes` / `agents` / `directories` / `workbuddy_labels` / `workbuddy_stages`）：否则两条任务会对同一会话重复恢复——`--init` 与 `--print-automation` 会显式告警。分区建议：研发负责人处理 `agents:["build"]` / 阶段 `GREEN`、`YELLOW`，测试负责人处理 `agents:["plan","test"]` / 阶段 `RED`。
- 角色范围五维（`nodes` / `agents` / `directories` / `workbuddy_labels` / `workbuddy_stages`）**均为空 = 全量**（单角色模式）；任一非空即启用该维，多维度之间是 **AND**。
- ⚠️ `workbuddy_stages` 一旦启用，**没有 workbuddy 任务元信息的会话 `tdd_stage=""` 会被两个角色同时排除**：纯 429 会话、普通中断会话都不在任一角色范围内。需要覆盖这类会话时，另跑一轮**不带 `--role`** 的 `--patrol`（防重复由恢复日志 + `↻resume:` 前缀 + 近窗保护保障）。
- `--project` 只在项目级安装时需要；`--role` 由自动化任务自带。

## 快速开始

```bash
cd <skill>/scripts

# 0) 首次使用先初始化（见上节）
python patrol.py --init

# 1) 配置自检
python patrol.py --check-config

# 2) 只读巡检（默认全部启用节点）
python patrol.py --inspect
python patrol.py --inspect --json > report.json     # 供自动化消费

# 3) 恢复演练（只读，先看会发生什么）
python patrol.py --resume --dry-run --explain --client local --limit 40

# 🔴 CHECKPOINT：先把演练输出拿给用户确认「恢复谁 / 为什么 / 怎么恢复」；
#    未经确认，不得执行第 4 步的实际恢复。

# 4) 实际恢复一轮（按供应商规则；--role 按角色范围过滤）
python patrol.py --patrol --explain
python patrol.py --patrol --role test_lead

# 5) 429 策略覆盖
python patrol.py --resume --no-switch-model   # 只用当前模型原地恢复
python patrol.py --resume --switch-only       # 429 直接换回退链模型
```

## 斜杠命令（快速操作）

`commands/` 下提供 6 条 OpenCode 自定义命令（源在此仓库；安装到 `~/.config/opencode/commands/` 即生效，保存后自动重载、无需重启）：

| 命令 | 作用 | 底层 |
|---|---|---|
| `/tdd-init` | 生成默认配置（机器级共用或项目级），不覆盖已有 | `--init` (+`--install-mode project --project`) |
| `/tdd-inspect` | 只读巡检，按节点分类汇报 + 需关注的会话 | `--inspect --explain` |
| `/tdd-dry-run` | 恢复演练：将恢复谁 / 为什么 / 怎么恢复（只读） | `--resume --dry-run --explain` |
| `/tdd-resume` | **真实恢复**：先演练→`question` 确认→执行 | `--patrol --explain` |
| `/tdd-check` | 配置 / 节点 / 角色 / 冷却自检 | `--check-config` + `--roles` + `--cooldowns` |
| `/tdd-automation` | 生成并创建双角色 automation 定时任务 | `--print-automation` |

命令体支持追加额外参数（`$ARGUMENTS`），例如 `/tdd-inspect --client local --since-hours 24`。安装：把 `commands/*.md` 复制到 `~/.config/opencode/commands/`（全局）或项目 `.opencode/commands/`（项目级）。

> 🔴 `/tdd-resume` 与 `/tdd-automation` 涉及真实动作（发续做指令 / 建定时任务），模板已内置「先演练 + `question` 确认」闸门；未经用户确认不得执行。

## 配置分层（共用 vs 项目级）

| 模式 | 配置位置 | 适用 |
|---|---|---|
| **共用（全局）** `install_mode: shared` | `~/.config/opencode-tdd/config.json` | 一台机器上的全部项目共用同一套节点/供应商规则 |
| **项目自己用** `install_mode: project` | `<项目>/.opencode-tdd/config.json` | 只服务单个项目（节点、角色范围、供应商规则可按项目定制） |

- 项目级配置**叠加在机器级之上**：同名字段项目覆盖机器级，`nodes` 按 `name` 合并（同名节点字段深合并、新节点追加），`vendor_rules` / `roles` 深合并。
- 指定项目：`--project <目录>`（会同时读取机器级 + 项目级）。
- 初始化生成的配置已自动探测本机 SQLite 与 `service.json` 端口，填好本地节点、双角色、`automation` 默认值。

## 配置（机器级，外置，不入版本库）

真值在 **`~/.config/opencode-tdd/config.json`**（模板见技能目录 `config.example.json`；`config.example.json` 只用 `${ENV}` / `<请填写>` 占位符、**不含真实凭证，可入库**）。真正含凭证的是**机器级 `config.json`**（在仓库外，天然不入库）与**项目级 `<项目>/.opencode-tdd/config.json`**（在仓库内生成时已被 `.gitignore` 忽略——`.opencode-tdd/`、`model_cooldowns.json`、`recovery_journal.json` 均不入库）。也可用 `--config <path>` 或环境变量 `OPENCODE_TDD_CONFIG` 指定。

### 节点 `nodes[]`

```json
{
  "name": "local",
  "scope": "local",                      // local | remote
  "base_url": "http://127.0.0.1:PORT",   // opencode HTTP API 地址（含 /api 前缀亦可，自动探测）
  "username": "opencode",
  "password": "${OPENCODE_SERVER_PASSWORD}",
  "api_version": "v2",
  "enabled": true,
  "concurrency_limit": 4,                // 每节点并发恢复上限
  "http_timeout": 15,                    // 可选：单次 HTTP 请求超时（秒），缺省 15
  "short_timeout": 6,                    // 可选：健康/前缀探测超时（秒），缺省 6
  "model_chain": ["opencode/hy4-flash-free", "axonhub/deepseek", "agnes/agnes-3.0-flash", "nvidia/nvidia/nemotron-3-ultra-550b-a55b"],  // 该节点换链顺序
  "local_db_path": "~/.local/share/opencode/opencode.db",  // 可选：本地 SQLite 只读巡检
  "notes": "节点用途"
}
```

- **本地节点**：优先用 `local_db_path`（本机 opencode 的 SQLite）做**零依赖只读巡检**——即使本机是 Rune web 壳、未暴露 HTTP API 也能巡检。**恢复**需要 HTTP API：若 `base_url` 不可达（如 web 壳返回 HTML 而非 JSON），该节点恢复**降级为只读上报**（不会误发指令）。
- **节点级模型链 `model_chain`**：每个节点自己的换链顺序（条目可为 `providerID/modelID` 或裸 `modelID`）。优先级：**节点 `model_chain` > 供应商 `fallback_chain` > 全局 `global_model_chain`**；不可用的模型会被该节点 `available_models()` 过滤，冷却中的模型跳过。`concurrency_limit` 为该节点并发恢复上限（`--check-config` 会打印两者）。
- **远程节点**：走 `base_url` 的 HTTP API（`OpenCodeClient`，零第三方依赖）。`enabled:false` 的节点不枚举、不探测。
- **前缀自适应**：`OpenCodeClient` 自动在根路径与 `/api` 间探测；以「返回体为 JSON」判定有效，避免把 web 壳误判为 API。若站点根路径是 web 壳 HTML 且 health 端点为 404，会进一步用只读 `/session` 是否返回 JSON 来识别 `/api` 前缀——此时 `base_url` 填站点根地址即可，不必手写 `/api`。

### 供应商规则 `vendor_rules[providerID]`

**这是 429 恢复的核心**。按会话绑定模型的 `providerID` 取规则：

```json
"vendor_rules": {
  "axonhub": {
    "name": "AxonHub",
    "strategy": "in_place_then_switch",   // in_place | switch | in_place_then_switch
    "in_place_first": true,               // 兼容写法：无 strategy 时据此推导
    "cooldown_seconds": 3600,             // 无 reset 提示时的冷却时长
    "cooldown_until_next": "08:00",       // 或冷却到下一个时钟点（优先于 seconds）
    "family_blackout": false,             // 是否对该 provider 家族整体拉黑窗
    "fallback_chain": ["deepseek", "qwen", "glm-5", "kimi", "MiniMax-M2"]
  }
}
```

- `fallback_chain` 条目可为完整 `providerID/modelID`，或裸 `modelID`（自动补当前 provider）。
- 策略：`in_place`=只用当前模型原地恢复；`switch`=直接换回退链；`in_place_then_switch`=先原地重试一次、若仍失败则换链（默认）。
- CLI `--no-switch-model` / `--switch-only` 可覆盖单个供应商策略。

### 运行参数 `patrol`

| 键 | 默认 | 说明 |
|---|---|---|
| `min_idle_minutes` | 15 | 「半途停下」判定阈值 |
| `recent_hours` | 12 | 只处理最近 N 小时有活动的会话（`0`=不限） |
| `since_hours` | 0 | CLI `--since-hours` 缺省值 |
| `session_enum_limit` | 1000 | 每节点枚举会话数上限（服务端单页硬上限 200，自动分页） |
| `resume_budget_secs` | 300 | **整轮**时间预算（枚举 + workbuddy 发现 + 恢复，跨节点累计，**不是每节点各一份**）；到点即停止本轮，保证一轮能在自动化任务的 `timeout` 内结束 |
| `per_node_budget_secs` | 0 | 每节点时间份额；缺省（0）= 整轮预算 ÷ 启用节点数（下限 30s）。防某个会话巨多的节点独占整轮预算、饿死其它节点 |
| `inspect_budget_secs` | 0 | `--inspect` 的整轮预算；缺省（0）沿用 `resume_budget_secs` |
| `recent_window_min` | 10 | 近窗保护：近期有活动的会话一律不碰 |
| `no_rate_limit_models` | `[]` | **保底模型**键列表（`providerID/modelID` 或裸 `modelID`）。这些模型在回退链选择时**永不因冷却被排除**——即使整条链其它模型都 429 冷却，仍能落到保底模型，避免「整链全冷却 → degraded」。默认空 = 不豁免（保持既有行为）；是否启用由配置显式声明。注意：保底模型**必须出现在该节点 `model_chain` / 供应商 `fallback_chain` 中**才会被选中。 |
| `push_max_attempts` | `3` | `--push` 失败重试的熔断上限：`failed` 任务重排队到 `attempts` 达此数即保持终态 `failed`（配合 `push_requeue_on_failed` 生效）。 |
| `push_requeue_on_failed` | `true` | `--push` 收结果遇 `failed`（没能干完）时，是否回 `pending` 下一轮重派（熔断未到）。默认 `true`；设 `false` 则失败即终态（不重试）。 |
| `push_worker_preamble` | `true` | `--push` 派发的指令末尾是否附 **worker 契约前言**（`[opencode-tdd 派发契约]`：task_id / dispatch_id / 节点 / 上报口径 + 分支与工作树规范）。关闭则只发原 `prompt`。 |
| `push_dependency_gating` | `false` | `--push` 是否启用**依赖门控**：`pending` 任务仅当 `depends_on` 全部 `done` 才派发（拆解后的拓扑排序）。默认关闭 = 不依赖过滤（保持既有行为）。 |
| `requirement_source.enabled` | `false` | 需求 intake 开关（opt-in）。默认关闭 = `--push` 不扫 git 提交、行为不变。 |
| `requirement_source.commit_pattern` | `需求\|feat\\\\(req\\\\)\|requirement` | 提交信息（subject）匹配即视为需求变更（`re.search`）。 |
| `requirement_source.processed_subdir` | `processed` | 已处理标记子目录（相对需求目录，需求目录由提交变更文件推导）。 |
| `requirement_source.max_commits` | `50` | 扫描的提交历史条数上限。 |

### 角色 `roles`

```json
"roles": {
  "dev_lead":  {"name": "研发负责人", "owner_id": "local",
                "scope": {"nodes": [], "agents": ["build"], "directories": [],
                          "workbuddy_labels": [], "workbuddy_stages": ["GREEN", "YELLOW", "IMPL"]}},
  "test_lead": {"name": "测试负责人", "owner_id": "local",
                "scope": {"nodes": [], "agents": ["plan", "test"], "directories": [],
                          "workbuddy_labels": [], "workbuddy_stages": ["RED"]}}
}
```

- `scope.nodes` / `scope.agents` / `scope.directories` / `scope.workbuddy_labels` / `scope.workbuddy_stages`：任一非空即启用该维度过滤（AND）；全空 = 全量。
- 阶段值是**可配置**的：`config.example.json` 给 dev_lead 配了 `["GREEN","YELLOW","IMPL"]`；若只要求 GREEN/YELLOW，改成 `["GREEN","YELLOW"]` 即可，test_lead 保持 `["RED"]`。两条任务的阶段集合不要重叠。
- `agents` 大小写不敏感；`directories` 为前缀匹配（会话 `location.directory`）；`workbuddy_labels`/`workbuddy_stages` 匹配会话关联任务的 `label` / `tdd_stage`（需 workbuddy 发现开启）。
- 自动化任务以 `--patrol --role <role>` 运行（mode=both 时先 `--patrol` 再 `--push`），只处理该角色范围内的会话。

### 自动化 `automation`

```json
"automation": {"enabled": true, "schedule": "0 */2 * * *", "roles": ["dev_lead", "test_lead"],
               "mode": "both", "push_task_dir": ""}
```

`--print-automation` 按 `roles` 生成任务、按 `schedule` 生成 cron；`--schedule` 可临时覆盖。`mode`（`patrol`/`push`/`both`）决定 cron 是只恢复、只派发还是先恢复再派发；`push_task_dir` 为 `--push` 的账本目录（默认 `docs/tdd`）。`--automation-mode` / `--push-task-dir` 可临时覆盖。

> **超时与预算**：自动化任务的 `timeout`（`--print-automation` 默认 `10 minutes`）必须**大于** `patrol.resume_budget_secs`（默认 300s）+ 每节点探测开销，否则任务会在预算内仍被超时杀掉。整轮预算由脚本内部强制——到点即停，绝不拖过自动化 `timeout`；节点过多时由 `per_node_budget_secs` 保证每个节点每轮都分到时间（不会让单节点饿死其它节点）。

### 需求 intake `requirement_source`

```json
"requirement_source": {"enabled": false, "commit_pattern": "需求|feat\\(req\\)|requirement",
                       "processed_subdir": "processed", "max_commits": 50}
```

`--push` 内嵌的**新需求 intake**：需求源是 git 提交——提交信息（subject）匹配 `commit_pattern`（`re.search`；非法正则退化为子串匹配）即视为**需求变更**，需求内容 = 该提交变更的文件（`git show --name-only`，`core.quotepath=off` 防中文路径转义）。`enabled=false`（默认）完全不参与，`--push` 行为不变；启用后需 `--role`（按角色分流），`--push-file` 单文件模式跳过 intake。

- **需求目录不固定约定**：产物与已处理标记放在**该提交变更文件所在的目录**（`<dir>/artifacts/<short>-<role>.json`、`<dir>/processed/<short>-<role>.json`，`<dir>` 由提交文件推导，不预先约定 `docs/requirements`）。需求内容 = 该提交变更的文件，所以放哪里跟着文件走。
- **角色分工**：`dev_lead` intake 会话做**任务拆分**（产物 `{"tasks":[...]}`）；`test_lead` intake 会话写**用户场景 + 测试用例**（产物 `{"scenarios":[...],"test_cases":[...]}`，导入取 `test_cases`，`scenarios` 只作元数据不建任务）。
- **幂等**：intake 任务 `task_id = "INTAKE-<short>-<role>"`；已处理判定为 `<dir>/<processed_subdir>/<short>-<role>.json` 存在。同一需求+角色只处理一次。
- **产物与派发**：intake 任务 `kind="intake"` 带 `intake={commit,short,msg,files,role,artifact,dir,processed_subdir}`，`workdir=repo`（worker 需在仓库内读文件 + 写产物 + git 提交）。产物由带 LLM 的 intake 会话写入 `<dir>/artifacts/<short>-<role>.json` 并 `git commit`（提交信息前缀 `INTAKE:<short>`）；`--push` 收结果时先 `git pull` 拿到产物，确定性导入派生任务（打 `run_id=REQ-<short>` 追溯需求）+ 写已处理标记（`git add`，随 `--push` 提交步骤一并 commit）。产物缺失/无效 → 视「没能干完」：`record_worker_done(failed)` → 熔断未到回 `pending` 重试，不写标记。
- **派生任务**：与 `--decompose` 导入同构（可带 `depends_on`、`verify`、`owner_role`），已存在 `task_id` 幂等跳过；本轮 `pending` 列表在收结果前已取，派生任务**下一轮**才派发（先收后派语义）。
- `patrol.py` 本身**零 LLM**：拆解/写用例由带 LLM 的 intake 会话完成，脚本只做确定性的 git 扫描、建任务与导入派发。

### 技能自升级 `self_upgrade`

```json
"self_upgrade": {"check_on_run": true, "remote": "origin/main",
                 "interval_secs": 3600, "auto_apply": true, "fetch_timeout": 15}
```

每次**调用技能**（跑 `patrol.py` 任意命令）时自动检查是否有新版本：先 `git status --porcelain`（有未提交改动则跳过，不覆盖本地工作），再 `git fetch`，若落后 `remote` 且工作树干净则自动 `git pull --ff-only`。`interval_secs` 内只检查一次（节流，避免每次调用都 fetch）；`--no-self-upgrade-check` 可临时跳过；`--self-upgrade` 手动强制检查（不受节流）。`check_on_run=false` 完全关闭。

> **自升级是 per-machine 的**：升级的是本机技能 git 仓库的工作树（junction 直接生效，`/reload` 或新会话读取新文件）。消费机需能连远端且仓库已配好；`git pull` 失败只告警，不中断当前命令。
> **测试离线**：测试套件通过环境变量 `OPENCODE_TDD_SKIP_SELF_UPGRADE` 关闭此检查，保证全量测试不碰网络/真实仓库。

### workbuddy 任务发现 `workbuddy`

```json
"workbuddy": {
  "enabled": true,
  "scan_session_dirs": true,        // 用会话 location.directory 向上反查账本
  "session_dir_up_levels": 2,
  "discover_roots": [],             // 可选：额外扫描根目录
  "max_depth": 3,
  "max_ledgers": 50
}
```

- 默认零配置即可：会话目录反查命中 `<项目>/.workbuddy/tasks.json`（支持 `.tdd/config.json` 的自定义 `workbuddy_dir`）。
- `--no-workbuddy` 关闭发现；`--workbuddy` 只处理任务关联会话。
- 账本只读，不写、不派发。

## 恢复策略矩阵

| 会话状态 / 错误 | 动作 | 证据 |
|---|---|---|
| `outcome=interrupted` | **原地恢复**：同会话重发续做指令 | 中断 = 可续做 |
| 半途停下（非终态 + 空闲 ≥ `min_idle_minutes`） | **原地恢复** | 未终结且长时间无进展 |
| `failed` + 传输层/连接层故障（`provider.transport`/`provider.error`/`provider.unknown` + 超时/连接词） | **原地恢复**；同一会话连续 `transport_stall_attempts_max` 次仍超时 → **换回退链模型** | 网络抖动，非配额问题；原地恢复不换模型，坏模型会一直原地卡死 |
| `failed` + 429/限流/日限额（`provider.free-limit`/`rate-limit`/`quota`/`429`） | **按供应商规则**：当前模型原地恢复 或 换回退链 | 见下节 |
| `failed` + 模型不可用（`provider.no-route`/退役/地域限制） | **换回退链**（先冷却当前模型，排除链首） | 模型侧不可恢复 |
| `failed` + 无法识别的错误 | 原地恢复（带卡死守卫） | best-effort |
| 会话关联的 workbuddy 任务在飞（`dispatched`/`pending`/`blocked`…） | 正常恢复，续做指令带任务上下文（task_id / tdd_key / 阶段） | 任务仍在推进 |
| 会话关联的 workbuddy 任务已收口（`done`/`superseded`/`canceled`…） | 跳过（`--force` 可覆盖） | 历史会话，避免噪音 |
| 运行中 / 近期有活动 / 已完成 / 恢复派生子会话 | 跳过 | 见「防误伤」 |

**一页命令速查**（分类判据见上表；此处只给命令映射）：

```
近期活动/↻resume:子会话/终态        → 跳过              → python patrol.py --inspect
interrupted / 空闲≥15min / 传输故障 → 原地恢复          → 先 --resume --dry-run --explain；人审确认后 --patrol
failed + 429/限流                    → 供应商规则        → --patrol（可加 --no-switch-model / --switch-only）
failed + 模型不可用                  → 换链(排除当前)    → --patrol（当前模型先冷却）
workbuddy 在飞任务会话               → 恢复(带任务上下文) → --patrol --workbuddy
workbuddy 已收口任务会话             → 跳过              → 确需处理才 --force
```

> 纯 429/普通中断会话**不带 workbuddy 元信息**：当角色启用了 `workbuddy_stages`，它们会被两个角色同时排除。覆盖这类会话请另跑一轮不带 `--role`、且关闭任务发现的命令：
> ```bash
> python patrol.py --patrol --no-workbuddy --explain
> ```

## 429 / 限流恢复协议（按供应商）

命中模型侧失败（429/限流/日限额）时：

1. **写冷却**：解析错误文本的 `reset at XXX`（有则冷却到该时刻）；否则按 `vendor_rules[provider]` 的 `cooldown_until_next` / `cooldown_seconds`；都没有则内置兜底 1 小时。冷却按**节点**分块，到期自动解禁。
2. **定策略**（`vendor_rules[provider].strategy`，可被 CLI 覆盖）：
   - `in_place`：**用当前模型直接恢复**——向原会话重发续做指令。
   - `switch`：**换回退链的模型恢复**——按 `fallback_chain` 取下一个**非冷却且该实例真实提供**的模型，**直接在原会话上发送续做指令**，并将模型切换记录到 journal（`from_model → to_model`）。不派生子会话，避免会话树膨胀。
   - `in_place_then_switch`（默认）：先原地重试一次；若仍失败（恢复日志已记录原地尝试）→ 升级换链。
3. **整链全冷却** → 降级暂停（记录最早解禁时间，不重试），下一轮自然重试。

> 关键实证：opencode 的失败错误**只在消息体**（`message.error` / `info.error`），`role` 可能为 `None`——巡检**全量遍历取最后一条带 error 的消息**，禁止按 role 过滤（否则漏判 429）。详见 `references/recovery-protocol.md`。

## 防误伤与安全纪律

- **近窗保护**：任何**近期有活动**（`recent_window_min`，默认 10 分钟）的会话一律不碰——可能是正在执行、刚恢复、或刚结束（`outcome` 未回写）。**实证**：当前正在运行巡检的会话 `outcome` 可能是陈旧 `failed`，若不加保护会被误判为可恢复而原地重发指令。
- **槽位**：并发恢复上限 `concurrency_limit`，只统计**真正运行的非终态会话**；近期终态由近窗保护单独跳过，不占位（否则僵尸失败会话会占满并发位）。**非终态但久无更新（超过 `recent_window_min`）的会话同样不占位**——API 对已实际结束的会话可能仍返回 `status=busy` 且不给 `idle` 时间戳，导致 `is_running()` 因 `idle` 缺失(0) 永久返回 `True`（实测：节点 248 存在 `outcome=""` / `status=busy` 但 `updated` 在 2 天前的会话，并发位被永久占满）。
- **运行中守卫**：对即将原地恢复的会话（`interrupted` / `midwork` / `failed`），先调用 `node.session_status(sid)` 核实实际 `running` 状态；`running=true` 则跳过恢复。**`session_status` 的 `running` 字段比 `list_sessions` 的 `time` 字段更准确**——实测本机会话因 `time` 缺 `idle` 被 classify 为 `midwork`，实际仍在执行，本守卫避免重复恢复正在运行的任务。
- **防重复派生**：恢复日志 `recovery_journal.json` 记录「会话→换链模型」；已换链的会话跳过，防止重复换链。`--force` 可忽略日志。
- **子会话已完成 → 父会话不再恢复**：父会话若**存在子会话 `succeeded`/`completed`**（如任务实际已由 subagent / 续做派生子完成），判父会话 `done` 跳过恢复。判定基于**会话树（DB 事实）**，不经 journal，故 `--force` / `--reset-journal` 也**不会**令其重新恢复——恢复一个已完成的任务没有意义，只会拿父会话旧模型再撞一次。
- **原地恢复卡死守卫**：连续 `stall_attempts_max` 次原地恢复消息数无增长 → 判疑似卡死，跳过并转人工。
- **传输超时换链守卫**：同一会话（同一模型）**原地恢复后仍传输超时**、累计达 `transport_stall_attempts_max`（默认 3）次 → 不再原地重试（原地恢复不换模型，会一直卡死在坏模型上），改**换回退链模型**直接在原会话恢复。计数在 `recovery_journal.json` 的 `inplace` 条目 `transport_attempts` 字段跨轮累计，换链后由「防重复换链」接管。
- **只读默认**：`--inspect`、`--resume --dry-run` 不写盘、不发指令。
- **禁止破坏性操作**：本技能只通过 opencode API 发续做指令，**不触碰 git 工作树、不 `git clean -x/-X`、不 `rm -rf`、不直接改 opencode DB**。

## 本地 vs 远程

| | 本地节点 | 远程节点 |
|---|---|---|
| 巡检来源 | 本机 SQLite（`local_db_path`，零依赖只读）；HTTP 可用则优先 API | HTTP API |
| 恢复 | HTTP API 可用则执行；不可用（Rune web 壳）→ **只读上报** | HTTP API |
| 典型 `base_url` | `http://127.0.0.1:<port>`（TUI/`opencode serve` 暴露的端口） | `https://opencode.example.com/api` |

> 本机为 **Rune web/桌面壳**时，根路径返回 HTML 而非 opencode API——巡检仍走 SQLite；若需要本地恢复，启动一个暴露 API 的 serve（示例，`<port>` 用实际端口，口令取 `~/.config/opencode/service.json` 或环境变量 `OPENCODE_SERVER_PASSWORD`）：
>
> ```bash
> opencode serve --hostname 127.0.0.1 --port <port> --cors
> ```
>
> 再把本地节点 `base_url` 配成 `http://127.0.0.1:<port>` 并 `--check-config` 验证 `http-api=可用`。

## 排障

- **`--check-config` 报节点不可达**：确认 `base_url` 正确、口令（`${OPENCODE_SERVER_PASSWORD}`）已设置；本地节点确认 `local_db_path` 存在。
- **恢复全是 report-only**：该节点未暴露 opencode HTTP API（如 Rune web 壳）。按「本地 vs 远程」节的 `opencode serve --hostname 127.0.0.1 --port <port> --cors` 启动服务并把 `base_url` 指向该端口，或把该节点改为远程 HTTP 节点。
- **会话反复不恢复**：检查 `--cooldowns` 是否仍在冷却；`--reset-journal` 解除防重复守卫；`--explain` 看判定原因。
- **`opencode.db` 很大**：巡检按 `time_updated` 倒序 + `LIMIT` 读取，只对候选会话读取消息尾；用 `--limit` / `--since-hours` 控制扫描量。
- **JSON 输出**：`--inspect --json` 的 stdout 为纯 JSON，可直接 `| jq`。

## 失败模式与处置（遇到 X → 做 Y）

| 失败现象 | 立即动作 | 兜底 / 禁止 |
|---|---|---|
| `--check-config` 报节点不可达 | 核对 `base_url`、口令 `${OPENCODE_SERVER_PASSWORD}`、本地 `local_db_path` | `enabled:false` 的节点不枚举；不要绕过校验强行恢复 |
| 本地 HTTP API 不可达（Rune web 壳返回 HTML） | 巡检继续走本机 SQLite；恢复降级为**只读上报** | 不要直接写 opencode DB；改用 `opencode serve` 暴露 API |
| workbuddy 账本 `.workbuddy/tasks.json` 损坏/不可读 | 跳过该账本，继续巡检其余节点；在巡检输出中说明未计入 | 不要重写账本；不要因单个账本失败中断整轮巡检 |
| 429 冷却或恢复日志目录不可写 | 停止恢复并报告路径错误；确认 `cooldowns_file` / `journal_file` 所在目录可写后重试 | 不要在写盘失败时继续发送续做指令（会失去防重复保护） |
| `--init` 目标配置已存在 | 默认不覆盖，提示用户；确需重建时由用户加 `--force` | 禁止静默覆盖含凭证的现有配置 |
| `tools.automation.create` 失败 | 保留 spec 文本，交用户手工创建 | 不要臆造命令或批量创建未确认任务 |
| 原地恢复后消息数不增长（连续 `stall_attempts_max` 次） | 判疑似卡死 → 跳过并转人工 | 不要无限原地重发 |
| 会话反复不恢复 | `--cooldowns` 看冷却；`--explain` 看判定；必要时 `--reset-journal` 解除防重复守卫 | `--reset-journal` / `--force` / `--clear-cooldowns` 属放宽守卫操作，**须用户先确认** |

🔴 **CHECKPOINT**：上表中标注的操作（实际恢复、放宽守卫、创建自动化任务）执行前必须获得用户确认；只读环节无需确认。

## 目录结构

```
opencode-tdd/
  SKILL.md
  config.example.json          # 机器级配置模板（复制为 ~/.config/opencode-tdd/config.json）
  test-prompts.json            # Darwin 效果评估用测试 prompt（2-3 条）
  scripts/
    patrol.py                  # 主入口（巡检/恢复/自检/冷却）
    opencode_client.py         # 零依赖 HTTP 封装（本地+远程）
    local_db.py                # 零依赖本地 SQLite 只读巡检
    workbuddy.py               # workbuddy 任务账本自动发现与会话关联（零依赖，只读）
  tests/
    test_patrol.py             # 全量离线测试套件（mock opencode 服务端 + 本地 SQLite）
  .opencode-tdd/            # 项目级安装时生成（install-mode=project）
    config.json                # 项目自己用的配置（叠加机器级）——含真实凭证，.gitignore 已忽略，禁止入库
  references/
    recovery-protocol.md       # 恢复协议与 429 供应商规则详解
    changelog.md               # 演进与拍板记录
```

## 测试

零依赖、离线可跑（内置 mock opencode HTTP 服务端 + 临时 SQLite），不会触碰真实会话：

```bash
cd <skill>
python tests/test_patrol.py      # 退出码 0 = 全部通过
```

覆盖：错误分类 / 模型引用 / 时钟与 reset 解析 / 冷却账本 / 会话分类 / 供应商策略；端到端（interrupted、midwork、传输超时、429 三种策略、CLI 覆盖、冷却优先级、回退链选择与降级、模型不可用换链、恢复日志防重复、原地卡死守卫、并发槽位、近窗保护、派发降级）；workbuddy 任务发现（目录反查 / 根扫描 / 索引 / unresolved / 收口跳过 / 角色阶段分区）；本地 SQLite 后端与全部 CLI 路径。
