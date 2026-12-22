---
description: 生成并创建双角色 automation 定时巡检任务（dev_lead / test_lead）
---

用 opencode-tdd 生成 automation 定时巡检任务规格，并在**用户确认**后创建。

**第 1 步：生成规格**

```powershell
python "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py" --print-automation $ARGUMENTS
```

（`$ARGUMENTS` 可加 `--schedule "0 */2 * * *"` 改 cron，默认每 2 小时；项目级安装加 `--project <项目目录>`。）

**第 2 步：🔴 逐条核对后再创建**

把 spec 数组的每条 `name` / `trigger.cron` / `action.command`（含 `--role` / `--project`）列给用户核对，确认：

- 两个角色（`dev_lead` / `test_lead`）范围**互斥**，不会对同一会话重复恢复；
- cron 间隔与 `timeout` 合理（`timeout` 须大于 `patrol.resume_budget_secs`，否则整轮会被杀）；
- 命令路径与 `--role` 正确。

用 `question` 工具请用户确认。**未经确认不得调用 `tools.automation.create`。**

**第 3 步：确认后创建**

```python
tools.automation.create(spec)   # spec 为上面 JSON 数组中的一项
```

**第 4 步：汇报** 已创建哪些任务、各自的 cron 与角色范围；若工具不可用或调用失败，**把 spec 文本原样交给用户手工创建，不要自行改写命令**。

补充提示：`workbuddy_stages` 一旦启用，没有 workbuddy 任务元信息的会话会被两个角色同时排除——需要覆盖这类会话时，另建一条**不带 `--role`** 的 `--patrol` 任务。