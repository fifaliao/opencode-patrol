---
description: 实际恢复一轮（真实发送续做指令）——先演练，再经用户确认后执行
---

🔴 **这是真实恢复**：会向 opencode 会话**真实发送**续做指令、派生子会话。严格按下面两步走，**未获用户明确同意前不得执行第 3 步**。

**第 1 步：演练（只读）**

```powershell
python "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py" --resume --dry-run --explain $ARGUMENTS
```

**第 2 步：汇报并确认**

把「恢复谁 / 为什么 / 怎么恢复（原地 还是 换链到哪档）」逐条列清给用户，然后用 `question` 工具请用户确认是否执行真实恢复。

**第 3 步：确认后才执行**

```powershell
python "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py" --patrol --explain $ARGUMENTS
```

**第 4 步：汇报结果**

用中文报告：实际恢复了几个（原地 / 换链分别多少）、换链目标模型、跳过了几个及原因、单轮是否触发时间预算。若输出出现 `[err]` 或异常，指出会话 id 并建议排查方向。

注意：

- `--patrol` / `--resume` 才是真实动作；`--dry-run` 才是只读演练，两者不要混。
- 恢复默认**不受并发配置限制**（只要有需要恢复的会话就恢复）。
- 防重复派生守卫（恢复日志 + `↻resume:` 前缀 + 近窗保护）在生效，无需手动去重。
- `--role dev_lead` / `--role test_lead` 可按角色范围过滤；`--workbuddy` / `--no-workbuddy` 开关 workbuddy 任务联动。