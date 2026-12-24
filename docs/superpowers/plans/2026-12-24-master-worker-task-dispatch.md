# 主节点→工作节点任务分发（--push）实现计划

> **面向 AI 代理的工作者：** 必需子技能：superpowers:subagent-driven-development（推荐）或 superpowers:executing-plans 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法来跟踪进度。

**目标：** 在 opencode-tdd 中实现 `--push`：主节点从 `docs/tdd/tasks.json` 读共享任务账本，负载均衡挑选最空工作节点，经 HTTP API `create_session`+`send_prompt` 直接建会话分发，并回写账本状态（pending→dispatched→done/failed），实现跨节点、跨角色（dev_lead/test_lead）接力。

**架构：** 新增独立模块 `scripts/task_queue.py`（账本读写 + 原子写 + git 同步助手；纯函数、git 命令注入可 mock、零依赖 patrol.py，避免循环依赖）；`patrol.py` 增加 `cmd_push()` 与 `--push/--push-file/--push-sync/--task-dir` 参数，复用现有 `Node`/`opencode_client`（`create_session`/`send_prompt`/`get_session`/`list_sessions`）与既有 `--role`/`--dry-run`。

**技术栈：** Python 3 stdlib（json/os/subprocess/tempfile）；现有 mock HTTP server 测试框架（`tests/test_patrol.py`，`check()`/`STATE`/`make_cfg`/`read_json`/`actions`）；无第三方依赖。

**背景参考（已批准设计规格）：** `docs/superpowers/specs/2026-12-24-master-worker-task-dispatch-design.md`（commit `59123bb`）。

---

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `scripts/task_queue.py` | 创建 | 账本读写、原子写、git 同步助手、状态机、节点选择（纯函数，零依赖） |
| `scripts/patrol.py` | 修改 | 新增 `--push` 系列参数 + `cmd_push()` 入口 + `main()` 接线 |
| `tests/test_patrol.py` | 修改 | 新增 `test_task_queue_*`/`test_push_*` 用例并在 `main()` 注册 |
| `SKILL.md` | 修改 | 版本 bump + `--push` 命令/账本格式说明 |
| `references/changelog.md` | 修改 | 新增版本条目 |
| `config.example.json` | 视需要 | 若加 `task_dir` 键则同步 |

---

## 任务 1：账本模块 `scripts/task_queue.py`

**文件：**
- 创建：`scripts/task_queue.py`

**公共接口（全部纯函数 / 可注入 git）：**

- `DEFAULT_TASK_DIR = "docs/tdd"`
- `ledger_path(task_dir)` → `os.path.join(task_dir, "tasks.json")`
- `new_task(task_id, title, prompt, workdir=None, agent=None, model=None, stage=None, owner_role=None)` → 任务 dict（`status="pending"`，其余字段空/None）
- `load_tasks(path)` → `list[dict]`（缺失/损坏返回 `[]`；非 list 返回 `[]`）
- `save_tasks(path, tasks)` → 原子写（`tmp + "." + pid` → `os.replace`；UTF-8、`ensure_ascii=False`、`indent=2`）
- `transition(task, new_status, **fields)` → 校验合法转移，非法抛 `ValueError`；合法则原地改 `status` 并 `update(**fields)`
- `pending_for(tasks, role=None)` → `status=="pending"` 且（`role` 为空或 `owner_role==role`）
- `dispatched_for(tasks)` → `status=="dispatched"`
- `free_slots(running, concurrency)` → `max(0, concurrency - running)`
- `pick_node(nodes, running_map)` → `(node_name, slots)` 按 `free_slots` 降序；全满返回 `None`
- `find_repo_root(task_dir)` → 向上找含 `.git` 的目录（`git -C` 用）；找不到返回 `task_dir`
- `run_git(repo, args, git="git")` → `subprocess.run([git, "-C", repo] + args, check=False, capture_output=True, text=True)`，返回 `(rc, stdout, stderr)`
- `git_pull(repo, git="git")` / `git_commit(repo, msg, git="git")` / `git_sync(repo, mode, git="git")`；`mode ∈ {none,pull,commit,both}`（`both`=pull 后 commit）

**合法状态转移：** `pending→dispatched`，`dispatched→done`，`dispatched→failed`，`pending→failed`（派发前取消）。

**任务步骤（TDD 小步，每步 2–5 分钟）：**

- [ ] 1.1 写失败测试 `test_task_queue_ledger()`：`load_tasks`(缺失)→`[]`；`save_tasks`→`load_tasks` 往返相等；写后无 `.tmp.*` 残留；坏 JSON→`[]`；`new_task` 默认 `status="pending"` 且含全部字段。
- [ ] 1.2 运行确认失败（`python tests/test_patrol.py`）。
- [ ] 1.3 实现 `ledger_path`/`new_task`/`load_tasks`/`save_tasks`（内联原子写，不依赖 patrol.py）。
- [ ] 1.4 运行确认通过。
- [ ] 1.5 写失败测试 `test_task_queue_state()`：`pending→dispatched` 合法；`dispatched→done` 合法；`dispatched→failed` 合法；`done→pending` 非法抛 `ValueError`；`pending→done` 非法抛 `ValueError`。
- [ ] 1.6 实现 `transition`。
- [ ] 1.7 运行确认通过。
- [ ] 1.8 写失败测试 `test_task_queue_pick()`：3 节点不同 running→选最多空位；全满→`None`；`pending_for` 按 `role` 只留匹配 `owner_role`（role=None 返回全部 pending）。
- [ ] 1.9 实现 `free_slots`/`pick_node`/`pending_for`/`dispatched_for`。
- [ ] 1.10 运行确认通过。
- [ ] 1.11 写失败测试 `test_task_queue_git()`：注入 fake `git`（记录调用）——`git_pull`→`["pull","--rebase"]`；`git_commit`→`["add","tasks.json"]` 后 `["commit","-m",msg]`；`git_sync("both")`→先 pull 后 commit；`find_repo_root` 从 `docs/tdd` 上溯到含 `.git` 的目录。
- [ ] 1.12 实现 `find_repo_root`/`run_git`/`git_pull`/`git_commit`/`git_sync`。
- [ ] 1.13 运行确认通过。
- [ ] 1.14 Commit：`feat(task_queue): 任务账本读写 + git 同步助手`。

---

## 任务 2：`patrol.py` 新增 `--push` 参数与 `cmd_push()`

**文件：**
- 修改：`scripts/patrol.py`

**参数（加在 `build_parser`/`add_arguments`）：**
- `--push`（`store_true`）——进入派发模式
- `--push-file <path>`——只派发单任务文件（可选；缺省用账本 `tasks.json`）
- `--push-sync {none,pull,commit,both}`——默认 `both`（先 pull 再 commit）
- `--task-dir <dir>`——账本目录，默认 `docs/tdd`
- 复用既有 `--role`（按 `owner_role` 过滤）与 `--dry-run`（只读演练）

**`cmd_push(cfg, args)` 流程：**
1. `task_dir = args.task_dir or cfg.task_dir or "docs/tdd"`
2. 若 `args.push_sync in ("pull","both")`：`git_pull(find_repo_root(task_dir))`（失败仅告警，不中断）
3. `tasks = load_tasks(ledger_path(task_dir))`（若 `--push-file` 给出则只读该文件为单任务列表）
4. **先收结果**：对 `dispatched_for(tasks)` 逐条 `get_session(dispatch_session)` 查 outcome；`succeeded/completed→done`，`failed→failed`，其余保持 `dispatched`
5. `pending = pending_for(tasks, args.role)`
6. 枚举候选节点 running 会话（`list_sessions` 分页 + `occupies_slot` 计数）→ `free_slots`；`--dry-run` 时也枚举但**不写盘**
7. 循环 `pick_node`：全满→跳过并记录；否则 `create_session(model=task.model, title=task.title, ...)` + `send_prompt(task.prompt)` → `transition(dispatched, dispatch_node=..., dispatch_session=..., dispatched_at=now_ms())`
8. `save_tasks`（`--dry-run` 跳过；`--push-file` 时写回对应文件）
9. 若 `args.push_sync in ("commit","both")`：`git_commit`（`--push-file` 只 add 该文件）
10. 打印摘要：`派发 X | 收结果 Y | 全满跳过 Z | 账本 tasks.json`

**任务步骤：**

- [ ] 2.1 写失败测试 `test_cli_push_args()`：`parse_args(["--push","--task-dir","X","--push-sync","pull","--role","dev_lead"])` 得到 `push=True`/`task_dir="X"`/`push_sync="pull"`/`role="dev_lead"`。
- [ ] 2.2 运行确认失败。
- [ ] 2.3 在 `build_parser`/`add_arguments` 加 `--push`/`--push-file`/`--push-sync`/`--task-dir`。
- [ ] 2.4 运行确认通过。
- [ ] 2.5 写失败测试 `test_push_end_to_end()`：mock 服务器 + `make_cfg`（2 节点：A 并发 10/运行 0，B 并发 4/运行 4）——造 `docs/tdd/tasks.json`（1 个 pending 任务，`owner_role=dev_lead`，`model="x/a"`），调 `cmd_push(cfg, args)`（`push_sync="none"`，不注入 git），断言：`STATE.log` 含 `create_session` 与 `send_prompt`；账本该任务 `status=="dispatched"`、`dispatch_node=="A"`、`dispatch_session` 非空；**只派到 A（B 全满被跳过）**。
- [ ] 2.6 运行确认失败（`cmd_push` 不存在）。
- [ ] 2.7 实现 `cmd_push`（按上述流程）。
- [ ] 2.8 运行确认通过。
- [ ] 2.9 写失败测试 `test_push_dry_run_readonly()`：`--dry-run` 时账本状态不变、`STATE.log` 无 `create_session`/`send_prompt`。
- [ ] 2.10 实现 `--dry-run` 分支（枚举+选节点但跳过建会话与写盘）。
- [ ] 2.11 运行确认通过。
- [ ] 2.12 写失败测试 `test_push_collect_result()`：账本已有 1 条 `dispatched`（`dispatch_session=ses_ok`，mock 该会话 `outcome=succeeded`）+ 1 条 `dispatched`（`dispatch_session=ses_bad`，`outcome=failed`）→ `cmd_push` 后前者 `done`、后者 `failed`。
- [ ] 2.13 实现收结果分支（第 4 步）。
- [ ] 2.14 运行确认通过。
- [ ] 2.15 Commit：`feat(patrol): --push 主节点→工作节点任务分发 + 状态回写`。

---

## 任务 3：`main()` 接线

**文件：**
- 修改：`scripts/patrol.py`

**任务步骤：**

- [ ] 3.1 写失败测试 `test_push_cli_main()`：构造 `sys.argv=["patrol.py","--push","--task-dir",tmpdir,"--push-sync","none"]` + `make_cfg`，`main()` 返回 0 且调用 `cmd_push`（用 `--dry-run` 断言输出含 `派发`/`收结果` 摘要或账本不变）。
- [ ] 3.2 实现：`main()` 中 `if args.push: return cmd_push(cfg, args)`（置于现有 `--resume`/`--patrol` 分支附近；`cfg` 加载复用现有逻辑）。
- [ ] 3.3 运行确认通过。
- [ ] 3.4 Commit：`feat(patrol): 接线 --push 到 main()`。

---

## 任务 4：文档、配置、回归

- [ ] 4.1 `SKILL.md`：front-matter `version` bump（锁步 changelog）+ 命令表新增 `--push/--push-file/--push-sync/--task-dir` 说明 + `docs/tdd/tasks.json` 账本格式（字段表 + 状态机 `pending→dispatched→done/failed`）。
- [ ] 4.2 `references/changelog.md`：顶部新增版本条目（rationale：补齐「只恢复不派发」缺口、跨角色接力、git 同步账本、负载均衡到最空节点）。
- [ ] 4.3 `config.example.json`：若 `cmd_push` 读取 `cfg.task_dir` 则补 `task_dir` 键模板；否则不改。
- [ ] 4.4 全量回归：`python tests/test_patrol.py`——新增用例全部通过；基线 9 项既有漂移仍失败（非本特性引入，验证非回归）。
- [ ] 4.5 Commit + push：`docs(tdd): --push 命令与账本格式文档，bump vX.Y.Z`。

---

## 验证（每任务 + 最终）

- 每任务独立可跑：`python tests/test_patrol.py`（新增用例过，基线 9 项既有漂移不变）。
- 最终真实演练（只读→真实）：`python patrol.py --push --dry-run --explain --task-dir docs/tdd`（只读演练，不改账本）→ 确认选点/收结果符合预期 → `python patrol.py --push --task-dir docs/tdd`（真实派发）。
- Windows GBK 控制台：设 `$env:PYTHONIOENCODING='utf-8'`。
