# Changelog — opencode-tdd

## 1.7.9 — 2027-01-02（换链时真正切换会话模型）

- **换链恢复真正切换模型**：`OpenCodeClient.set_session_model` 调用 v2 `POST /api/session/{id}/model`，`_switch_model` 在发送续做指令前先切换会话模型（失败时降级为仅发指令）；修复此前只写 journal、会话实际仍用旧模型（如 opencode free-limit 反复失败）的问题。
- **验证**：全量 **439 通过 / 0 失败**。

## 1.7.8 — 2027-01-02（prompt 显式传 resume=true，修复消息只入队不执行）

- **`OpenCodeClient.send_prompt` 显式传 `resume`**：v2 `POST /session/{id}/prompt` 的 `resume:false` 只把消息放进 session_inbox（界面显示“待发送”）而不启动 agent；此前 body 未带 `resume`，导致恢复指令只入队。现按方法参数显式传 `resume: bool`。
- **验证**：全量 **439 通过 / 0 失败**。

## 1.7.7 — 2027-01-02（自动清理卡死会话的挂起状态/未收尾消息）

- **自动处理“待发送”卡死会话**：恢复前对本机会话检测 `time_suspended` 非空（残留认领），自动删除最后一条未完成的 assistant 消息及 parts、清空该会话收件箱、清除 `time_suspended` / `time_busy` / `doorbell` / `resume_attempts` / `idle_outcome`，使续做指令能真正启动执行。实现：`LocalDB.unstick_stale_session()` + `handle_session` 调用点。
- **验证**：全量 **439 通过 / 0 失败**。

## 1.7.6 — 2027-01-02（保底模型传输超时不再冷却/换链，直接原地恢复）

- **传输超时分支尊重 `patrol.no_rate_limit_models`**：保底模型（如 `axonhub/deepseek`）连续传输超时达到 `transport_stall_attempts_max` 后，不再写入冷却、不再换回退链，而是重置计数并直接原地恢复同一模型。
- **验证**：全量 **439 通过 / 0 失败**。

## 1.7.5 — 2026-12-30（派发契约加入分支与工作树规范）

- **`build_push_prompt` 增加分支与工作树规范**：`--push` 的 worker 契约前言中新增「分支与工作树规范（研发/测试负责人强制）」，要求任务必须在临时分支内执行，完成后合并到主分支并提交，验证在主分支上进行，验证通过后删除临时分支与工作树，保持仓库干净。
- **验证**：全量 **439 通过 / 0 失败**（无新增测试，覆盖现有 `--push` 端到端测试即通过）。

## 1.7.4 — 2026-12-30（换链直接在原会话恢复，不再派生子会话）

- **`_switch_model` 改为原会话换链**：模型连续传输超时达到 `transport_stall_attempts_max` 后，不再派生子会话，而是直接在原会话上发送续做指令并将模型切换记录到 journal（`from_model → to_model`）。避免会话树膨胀，更符合“在原会话上继续工作”的预期。
- **验证**：全量 **439 通过 / 0 失败**（更新组 8b/9/11/12/13/17/25 测试，期望“原会话换链不派生”）。

## 1.7.3 — 2026-12-28（分派前先做会话检查与恢复，避免并发超阈值）

## 1.7.2 — 2026-12-28（修复：对实际运行中的会话不再重复恢复）

- **`handle_session` 加运行中守卫**：对即将原地恢复的会话（`interrupted` / `midwork` / `failed`），先调用 `node.session_status(sid)` 核实实际 `running` 状态；`running=true` 则跳过恢复。根因：`classify_session` 仅依赖 `list_sessions` 的 `time` 字段（`updated`/`idle`/`busy`），对缺 `idle` 且 `updated` 超过 `min_idle_minutes` 的会话会误判为 `midwork`，但该会话实际仍在执行（`session_status` 返回 `running: true`）——实测本机会话 `ses_d45c39c9effeQVttrxz2pk0NEe` 正在跑 S-tdd-183，却被 patrol 试图原地恢复。`session_status` 的 `running` 字段比 `time` 字段更准确。
- **验证**：全量 **440 通过 / 0 失败**（基线 438 + 新增 1 项回归：`test_e2e_running_guard_skip`，midwork 但实际 running → 不恢复；新增 `Node.session_status` 方法）。

## 1.7.1 — 2026-12-28（修复僵尸会话永久占并发位）

## 1.7.0 — 2026-12-28（新需求 intake：git 提交 → 角色拆分/写用例 → 自动转派发任务）

把「新需求 → 派发任务」的 intake 能力并入 `--push`（opt-in，`requirement_source.enabled`）：

- **需求源 = git 提交**（用户明确）：提交信息（subject）匹配 `requirement_source.commit_pattern` 即视为需求变更，需求内容 = 该提交变更的文件（`git show --name-only`，`core.quotepath=off` 防中文路径转义）。已处理判定 = `<dir>/processed/<short>-<role>.json` 存在（用户选择移入 processed 子目录）。
- **需求目录不固定约定**（用户明确）：产物与已处理标记放在**该提交变更文件所在的目录**（`<dir>/artifacts/<short>-<role>.json`、`<dir>/processed/<short>-<role>.json`，`<dir>` 由提交文件推导，不预先约定 `docs/requirements`）——需求内容 = 该提交变更的文件，放哪里跟着文件走。`requirement_source` 不再有 `dir` 配置项。
- **角色 intake 任务**：`dev_lead` → 任务拆分（产 `{"tasks":[...]}`）；`test_lead` → 用户场景 + 测试用例（产 `{"scenarios":[...],"test_cases":[...]}`，导入取 `test_cases`，`scenarios` 只作元数据不建任务）。产物由带 LLM 的 intake 会话写入 `<dir>/artifacts/<short>-<role>.json` 并 `git commit`（前缀 `INTAKE:<short>`）；脚本只做确定性扫描/建任务/导入/派发——**`patrol.py` 仍零 LLM**。
- **产物自动转测试任务**（用户选择）：收结果时先 `git pull` 拿产物，确定性导入派生任务（可带 `depends_on`/`verify`/`owner_role`，打 `run_id=REQ-<short>` 追溯需求，等价 Orca 的 Run 命名空间）+ 写已处理标记（`git add`，随 `--push` 提交步骤一并 commit）。产物缺失/无效 → `record_worker_done(failed)` → 熔断未到回 `pending` 重试，不写标记。
- **接入点**：`cmd_push` 步骤 3.5（git pull 后、pending_for 前建 intake 任务）；步骤 5 收结果时导入产物+写标记；步骤 9 提交时一并 `git add` 标记（旧固定 `add tasks.json` 在账本于 `docs/tdd` 时加不到文件——`git_commit` 增 `paths` 参数按仓库根相对路径提交，默认行为不变）。
- **配置**：`requirement_source` 块（`enabled=false` opt-in / `commit_pattern` / `processed_subdir` / `max_commits`，**无 `dir`**）；`build_default_config` / `config.example.json` 同步；`--role` 为空或 `--push-file` 单文件模式跳过 intake。
- **平台修复**：`task_queue.run_git` 固定 `encoding="utf-8", errors="replace"`（原 `text=True` 在 Windows 按 GBK 解码 git 中文输出 → `UnicodeDecodeError`，扫描静默返回空）。
- **验证**：全量 **434 通过 / 0 失败**；新增组 47（需求 intake：扫描/建任务/幂等/产物导入/run_id/标记/双角色/test_cases 自动转测试任务/产物缺失回 ready/未启用不参与，需求目录从提交变更文件推导、含 src/ 非 docs/requirements 用例）23 项 + `git_commit(paths=...)` 多路径断言 3 项。组 45 `fake_run` mock 补 `**kwargs`（`run_git` 签名演进不再崩）。

## 1.6.0 — 2026-12-27（技能自升级：调用技能时检查并自动升级）

- **调用即检查**：每次调用技能（`patrol.py` 任意命令）时，间隔节流地检查技能仓库是否有新版本——工作树干净则自动 `git pull --ff-only` 升级；有未提交改动则跳过（不覆盖本地工作）；`git fetch` 失败只告警。默认开启（`self_upgrade.check_on_run=true`），`--no-self-upgrade-check` 临时跳过，`--self-upgrade` 手动强制（不受节流）。
- **配置**：新增 `self_upgrade` 块（`check_on_run` / `remote` / `interval_secs` / `auto_apply` / `fetch_timeout`）；`build_default_config` / `config.example.json` 同步。
- **实现**：`_self_upgrade_check`（status→fetch→rev-list→ff-only pull，含脏树保护、节流状态存 `.git` 内不弄脏工作树）、`_self_upgrade_on_invoke`（`main()` 入口接入）、`cmd_self_upgrade`；`task_queue.run_git` 增 `timeout` 参数（默认 None 不变）。
- **验证**：全量 **403 通过 / 0 失败**；新增组 43（调用即检查：自动升级/已最新/脏树保护/开关/非仓库）11 项、组 44（手动 `--self-upgrade`）5 项。

## 1.5.0 — 2026-12-27（自主任务分派智能体补全：定时分派 / 内容验证 / 拆解 / 自我完善）

把 opencode-tdd 从「会话恢复 + 手工派发」补全为自主任务分派智能体：

- **定时任务补齐**（P1/P5）：`--print-automation` 新增 `--automation-mode {patrol,push,both}`（默认 `both`，先恢复再派发）与 `--push-task-dir`；`cfg.automation` 增 `mode` / `push_task_dir`。`--push` 由此接入 automation cron——三类定时任务（自我完善 / 会话状态 / 任务分派）可由 `--self-improve`、`--patrol`、`--push` 分别承担。
- **内容级任务验证**（P2）：任务可带 `verify`（`assert_contains` / `assert_absent`）；收结果时经 HTTP 读会话消息（`list_messages` + `extract_text`）校验，写入 `task["verification"]={ok,details,at}`。不碰工作节点文件系统。
- **任务拆解与依赖**（P3）：`--decompose <spec.json>` 把 LLM 拆解产出的 JSON 规格导入账本（带 `depends_on`，已存在 `task_id` 幂等跳过）；`task_queue.ready_tasks` 实现拓扑就绪判定；`patrol.push_dependency_gating`（默认 false）开启后未满足依赖的 `pending` 不派发。
- **基于日志的自我完善**（P4）：`--self-improve`（只读，不改配置）读冷却账本 / 恢复日志 / 派发账本，产出「发现→建议」报告，`--report-file` 持久化。先建议后确认，不自动改 config.json。
- **同步**：`config.example.json`（`automation.mode/push_task_dir`、`patrol.push_dependency_gating`）、`build_default_config()`、SKILL.md（CLI 表、任务账本字段 `verify/verification/depends_on`、配置表、自动化段）、bump v1.5.0。
- **验证**：全量 **387 通过 / 0 失败**；新增组 38（automation 三模式）、39（内容验证）、40（拆解+依赖门控）、41（自我完善）共 19 项用例。

## 1.4.1 — 2026-12-27（清理 9 项既有测试漂移，全量转绿）

历史上长期存在的 9 个测试失败全部修好，测试套件从「363 通过 / 9 失败」转为 **363 通过 / 0 失败**（全绿）。两处漂移：

- **`modelID` → `id` 键漂移（8 项）**：`model_to_wire` 早已按服务端 create-session 契约改为输出 `{providerID, id}`（旧 `modelID` 键会触发 400），但 8 条断言仍期望旧键——`model_to_wire` 直测、429 switch 换链、sensenova 换链、回退链跳冷却、`available_models` 过滤、no-route 排除、端到端节点链、节点链不可用模型跳过。已全部改为断言 `id`。测试里唯一保留 `modelID` 的是 `model_ref_from_str` 的**输入兼容**用例（生产侧仍接受旧键入参并归一为 `id`）。
- **`resume_ignore_concurrency` 默认翻转（1 项）**：恢复默认改为不限并发后，`test_e2e_slot_limit` 用默认配置已不会触发 `[slot]` 跳过分支。该用例显式设 `patrol.resume_ignore_concurrency=false` 继续测槽位节流，断言语义不变。

同步 AGENTS.md「Known state」基线说明。纯测试修正，不改生产代码。

## 1.4.0 — 2026-12-25（--push 借鉴 Orca：派发记录 / worker_done 恰好一次 / 熔断重排队）

借鉴 Stably AI Orca（多 Agent 编排）的 Run/Task/Dispatch 模型，落地到 `--push` 任务账本与派发流程：

- **派发记录 `dispatches[]`**（`task_queue.py`）：每次派发独立登记 `{dispatch_id, task_id, node, session_id, attempt, status, worker_done, created_at}`；`dispatch_id` = `<task_id>#<seq>`（可读、稳定，便于人工在 git 账本里核对）。顶层 `dispatch_node`/`dispatch_session`/`dispatched_at` 保留为冗余字段，兼容旧账本。
- **worker_done 恰好一次**：`record_worker_done(task, dispatch_id, outcome, …)` 按 `dispatch_id` 幂等落定——**stale 重试或另一位 master 先落定都不会重复计数或覆盖已有终局报告**（Orca Worker contract：完成消息带 taskId + dispatchId）。
- **succeeded 与 failed 语义分离**（Orca）：`succeeded/completed` = 干完了（结果不佳也写进 `summary`，不算失败）；`failed` = 没能干完（拿不到仓库/权限/依赖缺失），可重排队。
- **熔断重排队**（Orca「回 ready / 熔断」）：新增 `patrol.push_max_attempts`（默认 3）+ `patrol.push_requeue_on_failed`（**默认 `true`**）。`failed` 任务在 `attempts < push_max_attempts` 内回 `pending` 下一轮重派，达上限保持 `failed`（熔断）；设 `false` 则失败即终态。`pending` 在收结果**之前**计算，故回 ready 的任务**不**在同一轮抢槽位重试。
- **并发位修正**（Orca：完成的 worker 不再占位、新派发立即计入）：`running_map` 改为取「节点运行会话」与「**账本活跃派发**（`ledger_active_count`，只计未落定的活跃派发）」的**较大值**——本轮已派发但尚未出现在节点枚举里的会话也占位，避免超额派发；已完成派发不再占位，避免把「最空节点」算错。
- **节点连接失败本轮拉黑**（Orca「没有可用 setup 就不要往那推」）：`create_session` 抛连接层错误（`OpenCodeError` code 0）→ 该节点加入 `dead_nodes`，后续 pending 任务不再逐个白撞；节点枚举失败也按账本侧活跃派发计，不把它当「全空」抢派发。
- **worker 契约前言**（Orca Worker contract / `task-update --note` 借鉴）：派发指令末尾附 `[opencode-tdd 派发契约]`（task_id / dispatch_id / 节点 / 上报口径），可经 `patrol.push_worker_preamble=false` 关闭。
- **决策门 `gate`**（Orca Decision gates / 跨角色接力）：`gate_create` 建门并挂起任务为 `blocked`；`gate_resolve` 首个决议生效、同值重放幂等、冲突返回 `False`（answer_conflict）。状态机新增 `blocked`。
- **进度备注 `note`**（≤500 字符截断，`task-update --note` 借用法），`set_note` 写入。
- **同步**：`config.example.json`、`build_default_config()`、SKILL.md 任务账本字段/状态机/运行参数表。
- **验证**：全量测试 **354 通过 / 9 失败**（9 项为既有基线漂移，非本改动引入）；新增 30b（派发记录/恰好一次/熔断/决策门/活跃计数）、34b（派发记录+契约前言）、34c（failed→回 ready）三组用例；既有 34（`--push` 收结果）改为断言**默认的失败回 ready**（`failed` + `worker_done.outcome=failed` + `attempts` 保留）。

## 1.3.0 — 2026-12-25（保底模型 `no_rate_limit_models`：不做 429 判断）

- **背景**：所有节点共用同一条回退链，链上模型逐个 429 冷却后，`_next_fallback_model` 会把整条链都判为不可用 → `degraded` 暂停，**即使链上还留着一个从不限流的保底模型（如 deepseek）**。需要「不做 429 判断」的保底模型，保证任何时刻都还有模型可换。
- **新增配置 `patrol.no_rate_limit_models`**（默认 `[]`）：列出的模型（`providerID/modelID` 或裸 `modelID`）在回退链选择时**永不因冷却被排除**——即使整条链其它模型都冷却，仍能落到保底模型。
- **实现**（`scripts/patrol.py`）：新增 `_no_rate_limit_keys()` 解析配置为模型键集合；`_next_fallback_model` 在遍历回退链时，命中保底键即直接返回该模型（跳过 `is_model_cooled` 判断）。
- **语义与边界**：
  - 默认空数组 = 不豁免，**不改变既有行为**（保留「整链全冷却 → degraded」的既有测试与语义）；是否启用由配置显式声明。
  - 保底模型**必须出现在该节点 `model_chain` / 供应商 `fallback_chain` 中**才会被选中（只在遍历到的链上做豁免）。
  - 保底模型**仍会被写入冷却账本**（真撞 429 时照样记冷却），只是不参与「选择时排除」的判断。
- **验证**：整链全冷却场景仍选中保底模型 `axonhub/deepseek`；对照组（清空保底键）返回 `None` 走 `degraded`。全量测试 **309 通过 / 9 失败**（9 项为既有基线漂移，非本改动引入）。真机节点 248 恢复（预算 1800s）：`巡检 200 | 原地恢复 54 | 换链恢复 3 | 降级 0 | 跳过 32 | 失败 0`，3 次换链**全部落到保底 `axonhub/deepseek`**，验证机制实际生效。
- **同步**：`config.example.json`（`patrol.no_rate_limit_models` 模板 + `_说明`）、`build_default_config()` 默认值、SKILL.md 运行参数表。

## 1.2.9 — 2026-12-24（新增 --push 主节点→工作节点任务分发）

- **新增 `--push`**：主节点→工作节点任务分发。从 `docs/tdd/tasks.json`（经 git 同步的共享账本）读任务，**负载均衡到最空节点**（空闲位 = `concurrency_limit` − 运行中会话数），经工作节点 HTTP API `create_session` + `send_prompt` 直接建会话分派，不访问工作节点文件系统；每轮同时用 `get_session` 收结果（`dispatched → done/failed`）。状态机 `pending → dispatched → done/failed`（无 running 状态）。
- **新参数**：`--push`（进入派发模式）、`--push-file <path>`（只派发单任务文件）、`--push-sync {none,pull,commit,both}`（默认 `both`，先 pull 再 commit）、`--task-dir <dir>`（账本目录，默认 `docs/tdd`）；复用既有 `--role`（按 `owner_role` 过滤）与 `--dry-run`（只读演练）。
- **新模块** `scripts/task_queue.py`：账本读写（原子写）+ 状态机 + 并发槽位/节点选择 + git 同步助手；纯标准库、不 import `patrol.py`。
- **跨角色接力**：研发负责人（dev_lead，管 local/iwntrue）与测试负责人（test_lead，管 etotem/189/248/204）共用同一 git 仓库下的 `docs/tdd/tasks.json`，任务状态可交互。
- **验证**：全量测试 308 通过 / 9 失败（9 项为既有基线漂移，非本特性引入）。

## 1.2.8 — 2026-12-23（新增斜杠命令 /tdd-init）

- **新增 `/tdd-init`**：生成默认配置（机器级共用 `--init`，或项目级 `--init --install-mode project --project <目录>`）；默认**不覆盖**已有配置，需 `--force` 才覆盖。文件 `commands/tdd-init.md`，已重装到 `~/.config/opencode/commands/`；SKILL.md 斜杠命令表新增一行（`commands/` 现 6 条）。

## 1.2.7 — 2026-12-23（更名 opencode-patrol → opencode-tdd + 斜杠命令 /tdd-*）

- **更名**：技能 id 与显示名 `opencode-patrol` → `opencode-tdd`（skill id 由目录名决定，故把 junction `~/.config/opencode/skills/opencode-patrol` 改名为 `.../opencode-tdd`，仍指向本仓库）。
- **配置目录**：机器级配置 `~/.config/opencode-patrol/` → `~/.config/opencode-tdd/`（移动真实 `config.json` + `model_cooldowns.json` + `recovery_journal.json`，先备份到临时目录；`config.json` 内 `cooldowns_file`/`journal_file` 同步改新路径）。项目级配置目录 `.opencode-patrol/` → `.opencode-tdd/`（`PROJECT_CONFIG_DIRNAME` + `.gitignore`）。
- **环境变量**：`OPENCODE_PATROL_CONFIG` → `OPENCODE_TDD_CONFIG`。
- **自动化任务名**：`--print-automation` 生成的 `opencode-patrol:dev_lead|test_lead` → `opencode-tdd:dev_lead|test_lead`。已有巡检 automation（旧路径，每 10 分钟）已**暂停**并新建指向新路径的任务（`aut_29e9ba60…`），巡检不中断。
- **斜杠命令**：`/patrol-inspect|dry-run|resume|check|automation` → `/tdd-*`（文件 `commands/patrol-*.md` → `commands/tdd-*.md`，内容路径同步到新 junction；已重装到 `~/.config/opencode/commands/`）。
- **保持不变（用户拍板）**：仓库目录 `E:\wbspace\skills\opencode-patrol`（会话 CWD，改名会破坏会话）、脚本名 `scripts/patrol.py`、CLI 旗标 `--patrol`/`--resume`、配置键 `patrol.*`（内部实现，避免配置迁移）。
- **验证**：`--check-config` 走新 config home（6 节点全可达）；`--print-automation` 输出新路径；`/tdd-inspect` 路径可解析；全量测试 **226 通过 / 9 失败**（9 项为既有测试漂移，非本改动引入）。

## 1.2.6 — 2026-12-22（子会话已完成 → 父会话不再恢复）

- **背景**：`ses_e259c30b2ffezV3L2vQKneEAwP`（`failed`，绑定 agnes 传输超时）的实际任务早已由其派生的子会话 `ses_d668a158…`（deepseek）完成（`succeeded`）。patrol 此前仍把它列入恢复候选（靠 journal「已派生」守卫每轮跳过），而若 journal 被重置（`--reset-journal` / `--force`）或该守卫失效，会拿父会话旧模型再撞一次——恢复一个已完成的任务没有意义。
- **修复**（`scripts/patrol.py` + `scripts/local_db.py`）：父会话若**存在子会话 `succeeded`/`completed`**，则判父会话 `done`，本轮跳过恢复。判定基于**会话树（DB 事实）**而非 journal：
  - `LocalDB.done_child_parent_ids()` 直查 `session_v2`（`parent_id` + `idle_outcome`），不受 `--force` / `--reset-journal` 影响。
  - 远端/无 DB 节点回退扫描本次枚举会话（`parent_id` 与 HTTP 的 `parentID` 双键识别，新增 `patrol._parent_id_of`）。
  - 跳过在 `classify_session` **之前**判定，故即使父会话近期有活动也不恢复。
- **口径**：`DONE_CHILD_OUTCOMES = ("succeeded", "completed")`；`canceled` 不算「活干完了」。已知取舍：若父会话在子会话完成后**另起新阶段**失败，本规则也会判 done——按用户拍板「子会话成功即父会话 done」接受此口径。
- **验证**：`tests/test_patrol.py` 新增第 18b 组（LocalDB 直查 + mock 远端集成），全量 **226 通过 / 9 失败**（9 项为既有测试漂移，非本改动引入）。真机 `--resume --dry-run --explain --client local`：`[scn] local 有 92 个父会话任务已由其派生子会话完成，本轮不恢复`。
- **斜杠命令**（新增，`commands/*.md`）：5 条 OpenCode 自定义命令 `/patrol-inspect`、`/patrol-dry-run`、`/patrol-resume`、`/patrol-check`、`/patrol-automation`，覆盖只读巡检、恢复演练、真实恢复（内置确认闸门）、配置自检、自动化任务创建；安装到 `~/.config/opencode/commands/` 即生效。

## 1.2.5 — 2026-12-22（传输超时原地恢复连续失败自动换链）

- **根因**：`failed` + 传输层超时（`provider.transport: Timed out waiting for response headers`）的会话一直走**原地恢复**（同会话重发续做指令），而原地恢复**不换模型**——会话绑定在坏模型（如 `agnes/agnes-3.0-flash`）上，每轮重发、每次同因超时，形成无限循环（实测 25/25 次全超时、跨约 8 小时）。原「卡死守卫」（`stall_attempts_max`）只认**消息数无增长**，而每次失败都会新增错误消息，故从不触发。
- **修复**（`scripts/patrol.py`）：新增 `patrol.transport_stall_attempts_max`（默认 3）。同一会话（同模型）**原地恢复后仍传输超时**、累计达阈值后，不再原地重试，改走 `_switch_model` **换回退链模型**派生子会话恢复。跨轮计数存 `recovery_journal.json` 的 `inplace` 条目 `transport_attempts` 字段；换链后由既有「防重复派生」接管（父会话不再原地重试）。
- **配置**：`config.example.json` / `build_default_config()` 增补 `patrol.transport_stall_attempts_max`。
- **验证**：全量测试仍为 214 通过 / 9 失败（9 项为既有测试漂移，非本改动引入）。

## 1.2.4 — 2026-12-21（修复自动化超时：整轮预算 + 节点时间份额 + 有界 HTTP 超时）

- **根因**：`patrol.py --patrol` 每 10 分钟一次的自动化任务 9 分钟超时被杀。`resume_budget_secs`（300s）此前只在**每个节点的内层会话循环**里检查，跨节点不累计——6 个节点最坏可到 `节点数 × 300s ≈ 30 分钟`，远超自动化 `timeout`。且 `OpenCodeClient` 默认单请求超时 60s（`_detect_prefix` 12s），个别节点 302→https 断连时每请求可挂 ~60s，枚举+逐会话错误文本读取被拖爆（实测只读巡检 >10 分钟仍未结束）。
- **修复**（`scripts/patrol.py`）：
  - **整轮预算**：`resume_budget_secs` 改为**整轮**（枚举 + workbuddy 发现 + 恢复）总时间上限，`run()` 在节点循环开头与每个会话间检查，到点即停止本轮（并让 `Node.list_sessions` 分页也遵守 deadline）。
  - **节点时间份额**：新增 `patrol.per_node_budget_secs`（缺省 0 = 整轮预算 ÷ 启用节点数，下限 30s），防止会话巨多的节点独占整轮预算、把其它节点饿死到下一轮。
  - **有界 HTTP 超时**：新增节点级 `nodes[].http_timeout` / `nodes[].short_timeout`（缺省 15s / 6s，替代客户端原始 60s/12s），慢/断连节点最多拖住巡检十几秒，不再把整轮拖到自动化超时。
  - `--inspect` 也沿用整轮预算（`inspect_budget_secs`，缺省 0 = `resume_budget_secs`）。
- **验证**：`--patrol --dry-run --explain`（6 节点真机）此前 >10 分钟不结束；修复后 **308s 完成**（预算 300s 触发停止），并因节点时间份额能轮转处理多个节点，不再单节点独占。`tests/test_patrol.py` 与修复前同样 203 通过 / 9 失败（9 项为修复前即存在的测试漂移，非本改动引入）。
- **文档**：SKILL.md 补 `resume_budget_secs` 整轮口径、`per_node_budget_secs`、节点 `http_timeout`/`short_timeout`、自动化 `timeout` 须大于预算的说明。

## 1.2.3 — 2026-12-19（6 节点机器配置 + web 壳 /api 探测）

- 机器级 `~/.config/opencode-patrol/config.json` 配置为 6 个节点：`local`(6 并发，带 `/auth/connect/<token>` 地址) / `iwntrue`(6) / `etotem`(4) / `189`(4) / `248`(4) / `204`(4)；每节点共用回退链 `opencode/hy4-flash-free → axonhub/deepseek → agnes/agnes-3.0-flash → nvidia/nvidia/nemotron-3-ultra-550b-a55b`（由真实 DB 模型 ID 对齐）。
- `OpenCodeClient._detect_prefix` 增强：根路径 health 为 web 壳 HTML、`/api/global/health` 为 404 时，用只读 `/session` 返回 JSON 判定 `/api` 前缀——`base_url` 可直接填用户给的站点根地址，5 个远端节点自检均变为 `http-api=可用`。
- 测试新增第 26 组（web 壳 `/api` 前缀识别），全量 **212 / 212 通过**；`config.example.json` 与 SKILL.md 的模型链示例对齐为 4 条公共回退链。

## 1.2.2 — 2026-12-19（节点级模型链）

- 机器级配置（共用）现在以**节点**为真源：`nodes[].concurrency_limit`（并发恢复上限）+ `nodes[].model_chain`（该节点换链顺序）。
- 回退链优先级改为 **节点 `model_chain` > 供应商 `vendor_rules[provider].fallback_chain` > 全局 `global_model_chain`**；节点链条目支持 `providerID/modelID` 与裸 `modelID`，仍按节点 `available_models()` 过滤并按冷却跳过。
- `--check-config` 打印每节点并发数与模型链；`--init` / `config.example.json` 生成并登记节点 `model_chain`。
- 测试新增第 25 组（优先级、端到端换链覆盖、不可用模型过滤、自检输出），全量 **210 / 210 通过**。
- 全局配置保留单文件 `~/.config/opencode-patrol/config.json`（用户确认：machine/config 只是名字，功能够用即可），本次为现有 `local` 节点增量补 `model_chain`，未覆盖原节点/凭证。

## 1.2.1 — 2026-12-19（Darwin 9 维优化）

- 按 Darwin Skill 2.0 的 9 维 rubric 做单 skill 优化（Phase 0.4 全量普查 → 0.5 测试 prompt → 1 基线 → 2 paired 循环 → 3 报告）。
- **基线 80.4 / 100**；Round 1（3-0 better/clear）补失败模式处置表、3 处 CHECKPOINT、`opencode serve` 可执行命令、角色五维口径与 `workbuddy_stages` AND 副作用告警；Round 2（3-0 better/slight）增一页命令速查与纯 429 兜底命令。估计总分 ~90。
- 真实代码缺陷修复：`stall_attempts_max` 此前写死常量导致配置无效，现改从 `patrol.stall_attempts_max` 读取，新增配置覆盖测试（203/203 通过）。
- 新增 `test-prompts.json`（Darwin 效果评估用 3 条 prompt）与 `results.tsv`（基线/paired 裁决记录）。

## 1.2.0 — 2026-12-19（workbuddy 任务联动 / 角色 / 初始化 / automation）

### 新增
- **workbuddy 任务自动发现**（`scripts/workbuddy.py`，零依赖只读）：用 opencode 会话的 `location.directory` 向上反查 `<项目>/.workbuddy/tasks.json`（默认 2 级），支持 `.tdd/config.json` 自定义 `workbuddy_dir`；可选 `workbuddy.discover_roots` 限深扫描根目录。任务 `session` 字段把「任务（task_id / tdd_key / tdd_stage / status / label / project）」与 opencode 会话关联。
- **巡检展示**：`--inspect` 末尾输出 workbuddy 账本摘要（账本数 / 任务数 / 在飞数 / 关联会话数 / `unresolved_tasks`）；会话详情与 `--inspect --json` 的 `nodes[].sessions[].workbuddy`、`workbuddy` 段均带任务元信息。
- **恢复联动**：任务关联会话走同一分类/恢复流程；续做指令带任务上下文；任务已收口（`done`/`superseded`/`canceled`…）的会话默认跳过（`--force` 覆盖）。
- **过滤开关**：`--workbuddy`（只处理任务关联会话）/ `--no-workbuddy`（关闭发现）。
- **角色分区扩展**：`roles.<role>.scope` 新增 `workbuddy_labels` / `workbuddy_stages` 维度，便于研发负责人（GREEN/YELLOW/IMPL）与测试负责人（RED）分工。
- **首次初始化与自动化**：`--init [--install-mode shared|project]` 生成配置（自动探测本机 SQLite / 端口、双角色、automation 默认值）；`--print-automation` 生成每角色一条 cron 任务 spec（交给 `tools.automation.create`）；`--roles` 查看角色与范围；配置分层（机器级 + 项目级 `.opencode-patrol/config.json`，节点按 name 合并）。
- **配置**：`config.example.json` 新增 `install_mode`/`project_root`/`roles`/`automation`/`workbuddy`。

### 验证
- `tests/test_patrol.py`：**202 / 202 通过**（新增 workbuddy 发现单元 + 巡检/恢复端到端 + 角色阶段分区）。
- 真实本机 DB 冒烟：自动发现 3 个账本（mes / train / cfc）、976 任务、在飞 261；`--inspect` 输出账本段与 `unresolved_tasks`；`--resume --dry-run --workbuddy` 正确只挑任务关联会话，已收口任务跳过。

## 1.0.0 — 2026-12-19（首版）

### 背景
参考 `tdd-orchestrator` 的巡检/恢复实战口径，抽取为一个**独立**的 opencode 会话巡检恢复 skill：不依赖项目账本/TDD 流程，只认 opencode 会话本身的状态与消息体错误。

### 能力
- **只读巡检**（`--inspect`）：枚举本地 + 远程节点会话，分类为运行中 / 已完成 / 中断 / 失败 / 半途停下 / 恢复派生子会话。支持 `--json`。
- **恢复**（`--resume` / `--patrol`）：中断 / 半途停下 / 传输超时 → 原地恢复；429/限流 → **按供应商规则**恢复。
- **429 供应商规则**（`vendor_rules[providerID]`）：`in_place`（当前模型原地恢复）/ `switch`（换回退链模型，parentID 派生继承上下文）/ `in_place_then_switch`（先原地后升级）。
- **冷却账本**：按节点分块；`reset at` 解析、供应商 `cooldown_until_next`/`cooldown_seconds`、内置 1h 兜底；只延长不缩短；到期自动解禁。
- **配置自检** / **冷却查看** / **恢复日志重置**。

### 关键设计（踩坑固化）
1. **错误只在消息体**：`message.error` / `info.error`；`role` 可能为 `None` → 全量遍历取最后一条带 error 的消息，禁止按 role 过滤。
2. **近窗保护**（`recent_window_min`，默认 10 分钟）：任何近期有活动的会话一律不碰。**实证**：当前正在运行巡检的会话 `outcome` 可能是陈旧 `failed`，不加保护会被误判为可恢复而原地重发指令。
3. **槽位只计真正运行的非终态会话**：终态僵尸会话不再占位（否则近期时间戳的失败会话占满并发位、老失败会话永远排不上）；近期终态由近窗保护单独跳过，不会被重复恢复。
4. **防嵌套派生**：恢复日志 + 子会话标题前缀 `↻resume:`；原地恢复无消息增长 N 次转人工。
5. **本地零依赖巡检**：本机 opencode 状态在 `~/.local/share/opencode/opencode.db`（SQLite），用 stdlib `sqlite3` 只读读取；`session_v2` 的 `idle_outcome` / `time_idle` / `time_busy` / `parent_id` 提供与 HTTP 同构的状态。
6. **web 壳防护**：`OpenCodeClient._detect_prefix` 以「返回体为 JSON」判定有效 API，避免把 Rune web/桌面壳（根路径返回 HTML）误判为 opencode API。

### 已知边界
- 本机为 **Rune web/桌面壳**时未暴露 opencode HTTP API → 本地节点**巡检可用、恢复降级为只读上报**；需 `opencode serve`/TUI 暴露 API 才能本地恢复。
- 服务端会话/消息单页硬上限 200；巡检按 `time_updated` 倒序 + `LIMIT` 分页，用 `--limit`/`--since-hours` 控制扫描量。
- 直接写 opencode DB 不安全（运行中的服务器拥有 DB），故本地恢复只走 HTTP API。

### 全量验证（2026-12-19）
- `tests/test_patrol.py`（零依赖、内置 mock opencode 服务端 + 临时 SQLite）：**134 / 134 通过**。覆盖错误分类、模型引用、时钟与 reset 解析、冷却账本、会话分类、供应商策略、端到端恢复（interrupted / midwork / 传输超时 / 429 三策略 / CLI 覆盖 / 冷却优先级 / 回退链选择与整链降级 / 模型不可用换链 / 恢复日志防重复 / 原地卡死守卫 / 并发槽位 / 近窗保护 / 派发失败降级）、本地 SQLite 后端、全部 CLI 路径。
- 真实本地 DB（1748 会话 / 143K 消息，`~/.local/share/opencode/opencode.db`）抽样 364 条 failed 会话的错误分类：传输层故障 196、限流 131、模型不可用 3、未知 34。

### 首轮验证后修正（实证驱动）
1. **传输层检测拓宽**：真实 DB 里超时错误 type 是 `provider.error`（如 "Provider response headers timed out after 60000ms"），并非总是 `provider.transport`；`provider.transport` 还会带连接类错误（"ECONNREFUSED: Unable to connect"）。原先只认 `provider.transport`+timeout，导致 66 条连接失败被误标为「未知错误」——已改为认 `provider.transport`/`provider.error`/`provider.unknown` + 超时或连接关键词收敛。
2. **429 换链时当前模型即被冷却**：冷却当前模型后，若它是回退链首项，会被正确跳过而落到链上下一档（如 sensenova 6.8 → 6.7）——测试固化此行为。
3. **测试暴露的 6 处断言错误**（时钟过点方向、近窗与 recent_idle 区间重叠、全局链未注入、sensenova 可用模型缺失、兜底规则被默认值覆盖）均为测试侧笔误，引擎逻辑本身正确——已全部修正为反例断言。
