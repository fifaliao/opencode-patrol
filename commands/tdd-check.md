---
description: 配置 / 节点 / 角色 / 冷却自检（只读）
---

用 opencode-tdd 做一次**只读自检**，逐项确认配置与运行环境是否健康。依次运行：

```powershell
$P = "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py"
python $P --check-config $ARGUMENTS
python $P --roles
python $P --cooldowns
```

用中文分三块汇报：

1. **配置与节点可达性**：每个启用节点的 HTTP API / 本地 SQLite 是否可达、模型链是否非空、并发位。不可达的节点明确指出并给排查建议（地址、口令、`/api` 前缀、超时）。
2. **角色范围**：`dev_lead` / `test_lead` 的 `nodes` / `agents` / `directories` / `workbuddy_labels` / `workbuddy_stages` 是否已分区且**互斥**；全空（=全量）时提醒——两个角色会重复恢复同一批会话。
3. **模型冷却**：当前处于冷却的模型、剩余时间、触发原因。若某节点全链模型都在冷却，指出恢复会退化的风险。

末尾给一句整体结论（可正常巡检恢复 / 需先修什么）。**不要修改任何配置文件**；如需调整，给具体建议由用户决定。