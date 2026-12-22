---
description: 恢复演练（只读）：打印「将恢复谁 / 为什么 / 怎么恢复」，不实际发送指令
---

用 opencode-tdd 做一次**恢复演练**：全程只读，不发送任何续做指令、不写盘、不改 journal。

运行（`$ARGUMENTS` 可选，例如 `--client local --limit 40`）：

```powershell
python "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py" --resume --dry-run --explain $ARGUMENTS
```

跑完后用中文按节点汇报，逐条列清：

1. **将恢复谁**：会话 id 前 12 位 + 标题 + 当前模型。
2. **为什么**：分类判定（中断 / 失败 / 半途停下 / 429 限流 / 传输超时…）。
3. **怎么恢复**：**原地恢复**（同会话重发、不换模型）还是**换回退链模型**（`parentID` 派生子会话）；若换链，标出换到哪一档模型。
4. **跳过谁、为什么**：近窗保护 / 已换链派生 / 恢复派生子会话（防嵌套）/ 子会话已完成 / 已收口 workbuddy 任务 等。

末尾给一句建议：可以进入真实恢复，或先调整范围（`--role` / `--client` / `--since-hours`）。

**不要执行真实恢复**。确认无误后，提示用户用 `/tdd-resume`。