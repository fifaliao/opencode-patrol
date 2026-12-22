---
description: 只读巡检 opencode 会话：分类统计（运行中/完成/中断/失败/半途停下），不改任何状态
---

用 opencode-tdd 做一次**只读巡检**（不写盘、不发任何恢复指令），看看当前会话状态。

运行（`$ARGUMENTS` 是可选的额外参数，例如 `--client local --since-hours 24 --limit 50`）：

```powershell
python "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py" --inspect --explain $ARGUMENTS
```

> git-bash / WSL 下把 `$env:USERPROFILE` 换成 `$HOME`、反斜杠改正斜杠。若脚本不在该位置，先 `--check-config` 定位。

跑完后用中文简明汇报：

- 按节点列出**会话总数与分类计数**：运行中 / 已完成 / 中断 / 失败 / 半途停下 / 其它。
- **需要关注的会话**：`failed` 且是传输超时、`interrupted`、半途停下——给会话 id 前 12 位 + 标题 + 当前模型，按紧急度排序。
- 被守卫跳过的会话（如「任务已由其派生子会话完成」「此前已换链派生」「近窗保护」）只报数量，不必逐条展开。
- 若某节点不可达或枚举失败，明确指出并给下一步建议。

**不要执行任何恢复**。如需恢复，提示用户改用 `/tdd-dry-run`（只读演练）或 `/tdd-resume`（真实恢复）。