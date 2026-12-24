# 设计：主节点 → 工作节点任务分发（`--push`）

- **日期**：2026-12-24
- **仓库**：`e:\wbspace\skills\opencode-patrol`
- **状态**：已批准（用户拍板 4 项决策 + 1 项补充）

## 1. 目标

让 opencode-tdd 具备「主节点向工作节点**推任务** + 跨节点**恢复**」能力——这是本技能的主要定位，补齐当前「只恢复、不派发」的缺口。

现状能力矩阵（已核实）：

| 能力 | 现状 |
|---|---|
| 恢复其他节点会话 | ✅ 已具备（`--inspect`/`--resume`/`--patrol` 对远程节点走 HTTP API `send_prompt`） |
| 主节点→工作节点推任务 | ❌ 缺失（`OpenCodeClient.create_session()` 已有，但 `patrol.py` 无命令暴露「建会话+发 prompt」到远程） |
| 任务派发语义 | 生态里归 tdd-orchestrator（`workbuddy.py` 定位注释「只读、绝不写账本、不派发」） |

## 2. 用户决策（已拍板）

1. **任务交互**：`docs/tdd/tasks.json` 共享任务账本，**和任务说明一起放 `docs/tdd/`，通过版本工具（git）同步**——所有节点从同一 git 仓库读到同一份任务状态，实现跨节点、跨角色接力。
2. **目标节点选择**：负载均衡到**最空节点**（空闲位 = `concurrency_limit` − 运行中会话数）。
3. **推任务通道**：走工作节点 **HTTP API 直接建会话**（`create_session` + `send_prompt`），不访问工作节点文件系统。
4. **主节点**：运行 `--push` 的节点即主节点；它读取并推进 `docs/tdd/tasks.json` 里的任务。
5. **补充**：账本位置支持 **`--task-dir <目录>` 覆盖**（默认 `docs/tdd`）。

## 2.1 状态共享与 git 同步

- 账本 `docs/tdd/tasks.json` 是 **git 跟踪文件**，和任务说明（`docs/tdd/*.md`）同目录提交。
- **同步模型**：主节点 `--push` 更新账本后 `git add + commit`（可由用户/上层再 push）；其他节点拉取最新 commit 即可看到跨角色流转后的状态。**多写者**（主节点推进 + 工作节点/角色回写结果）依赖 git 的提交-拉取协调。
- **不并发写同一文件**：每次 `--push` 前先 `git pull`（或读最新），改完即写盘提交；`_atomic_write_json` 保证单次写入原子，git 负责跨节点一致性。
- **说明文件与账本同目录**：`docs/tdd/<任务id>.md` 存任务详细说明（prompt 正文），`tasks.json` 存状态机（谁在哪个节点、什么阶段、结果）。任务说明可被所有节点读到，作为执行上下文。

## 3. 核心概念

在运行 `--push` 的节点（主节点）工作目录下，`docs/tdd/tasks.json`（可用 `--task-dir` 覆盖）作为**共享任务账本**：

```json
{
  "version": 1,
  "updated_at": "2026-12-24T10:00:00+08:00",
  "tasks": [
    {
      "id": "TDD-S-001",
      "title": "为 wms.asn.pageQuery 写契约级单测",
      "prompt": "……任务指令文本……（也可存 docs/tdd/TDD-S-001.md）",
      "workdir": "e:/wbspace/.../project",
      "agent": "build",
      "model": "axonhub/deepseek",
      "stage": "GREEN",
      "status": "pending",            // pending | dispatched | done | failed
      "owner_role": "dev_lead",       // 负责该任务的角色（dev_lead / test_lead）
      "dispatch_node": "",            // 派发到的节点名
      "dispatch_session": "",         // 工作节点上的会话 id
      "dispatched_at": "",
      "result": ""                     // 完成/失败摘要
    }
  ]
}
```

**账本与 workbuddy 分离**：`docs/tdd/tasks.json` 是新账本、由 `--push` 写；`workbuddy.py` 继续只读 `.workbuddy/tasks.json`，两者不混淆。

## 4. 数据流（一次 `--push` 轮次）

```
主节点（运行 --push 的节点）
  0. 先同步：git pull（或读最新 commit 的 tasks.json），确保看到其它节点回写的状态
  1. 读 docs/tdd/tasks.json 的 pending 任务（属当前角色范围：owner_role 匹配或全量）
  2. 对每个 pending：
       a. 枚举全部启用工作节点，算每个节点「空闲位 = concurrency_limit - 运行中会话数」
       b. 选空闲位最大的节点（负载均衡到最空节点；全满则跳过待下轮）
       c. 通过该节点 HTTP API：create_session(agent, model, directory=workdir) + send_prompt(prompt)
       d. 回写任务条目 status=dispatched, dispatch_node, dispatch_session, dispatched_at
  3. 对已 dispatched 任务：
       a. 查 dispatch_session 的 outcome（工作节点 HTTP API get_session）
       b. succeeded/completed → status=done, result
       c. failed → status=failed, result（留待恢复逻辑）
       d. 其它（运行中/无终态）→ 保持 status=dispatched，待下轮再收结果
  4. 写盘 tasks.json（原子），git add + commit（供其他节点拉取接力）
```

## 5. 与现有恢复联动

- **`--push` 只负责分发 + 收结果**，不负责恢复。恢复仍由现有 `--patrol`/`--resume` 对工作节点上的会话做（`dispatch_session` 指向哪个节点，`--patrol` 就恢复哪个节点——已具备）。
- **账本关联恢复**：巡检时读 `docs/tdd/tasks.json`，把 `dispatch_session` 关联到任务元信息（复用 `workbuddy.py` 的 task 元信息结构），使续做指令能带任务上下文（task_id / tdd_key / stage / owner_role）。
- **跨角色接力**：`owner_role` 标记任务归属；`--push --role <role>` 只推本角色任务。test_lead 完成 RED 后回写 `stage=GREEN` + 释放会话，dev_lead 下次 `--push --role dev_lead` 从 git 拉取看到新 stage 并接力到 GREEN。两角色在不同节点，靠 git 同步账本看到彼此状态。

## 6. 命令行接口

```powershell
python patrol.py --push [--task-dir <目录>] [--role <dev_lead|test_lead>] [--node <只推指定节点>] [--limit N] [--dry-run] [--explain]
python patrol.py --push-file <path.json> [--task-dir <目录>]   # 仅导入任务进账本（不推送）；随后另跑 --push 分发
python patrol.py --push-sync [--task-dir <目录>]               # 仅 git pull 同步账本到最新（不推送）
```

- `--task-dir <目录>`：覆盖默认账本目录 `docs/tdd`（账本文件为 `<目录>/tasks.json`，说明文件同目录）。
- `--push` 无参数 = 一轮：同步(git pull) → 分发 pending + 回收结果 → 写盘 + git commit。
- `--role <role>`：只处理 `owner_role` 匹配的任务（跨角色接力时的本角色视图）。
- `--dry-run`：只读，打印会推给谁/用什么模型，不建会话、不写账本。
- 默认跳过已有 `dispatch_session` 且未完成的任务（防重复派发）；`--force` 可重派。

## 7. 安全纪律（沿用现有）

- 只读默认：`--push --dry-run` 不写盘、不发指令。
- 负载均衡只选**空闲位 > 0** 的节点；全满 → 本轮不推，下轮再试（不排队等待）。
- 防重复：账本里已 `dispatched` 未 `done` 的任务不重推；会话标题加 `↻push:` 前缀便于溯源。
- 单轮预算复用 `resume_budget_secs`，到点即停。

## 8. 实现要点

- **新增模块**：`scripts/task_queue.py`（零依赖：读账本、原子写回 `_atomic_write_json` 同款、git pull/commit 同步助手）。
- **patrol.py**：
  - 新增 `--push` / `--push-file` / `--push-sync` / `--task-dir` 参数，`cmd_push()` 入口。
  - 负载均衡选节点：复用 `enabled_nodes()` + `node.list_sessions()` 统计运行中数。
  - 分发：`node.cc().create_session()` + `node.cc().send_prompt()`。
  - 收结果：`node.cc().get_session()` 判 outcome。
  - 角色接力：按 `owner_role` 过滤，`--role` 传入。
- **opencode_client.py**：无改动（`create_session`/`send_prompt`/`get_session` 已存在）。
- **git 同步**：账本目录 `docs/tdd/` 在 git 仓库内；`--push` 前置 `git pull`，写盘后 `git add`（commit 由用户/上层执行，或 `--commit` 选项）。

## 9. 测试

- 复用现有 mock HTTP server 框架，新增：
  - 负载均衡选最空节点（空闲位最大者优先）
  - 状态机：pending → dispatched → done / failed
  - 防重复派发（已 dispatched 未 done 不重推）
  - `--dry-run` 只读（不建会话、不写账本）
  - 账本读写原子性、`--task-dir` 覆盖生效
  - 全满节点跳过、待下轮
  - `--role` 过滤：只推 `owner_role` 匹配的任务（跨角色接力）
  - git 同步助手：pull 拉新、commit 写回（mock git 命令）
- 回归：现有 226 通过 / 9 失败基线不破。

## 10. 范围外（YAGNI）

- 不做 workbuddy 账本写入（保持其只读纪律）。
- 不做任务优先级/依赖、跨节点任务迁移、节点故障转移。
- 不做任务重试策略（恢复交给现有 `--patrol`）。
