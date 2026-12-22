---
description: 初始化 opencode-tdd 配置（机器级共用或项目级），生成默认配置并给出下一步
---

用 opencode-tdd 生成一份默认配置（机器级共用，或项目级 `.opencode-tdd/config.json`）。**默认不覆盖已有配置**，需要覆盖才加 `--force`。

```powershell
$P = "$env:USERPROFILE\.config\opencode\skills\opencode-tdd\scripts\patrol.py"

# 机器级共用（默认）：生成 ~/.config/opencode-tdd/config.json
python $P --init $ARGUMENTS

# 项目级：为指定项目生成 <项目>/.opencode-tdd/config.json
python $P --init --install-mode project --project <项目目录>
```

说明：

- **不覆盖**：目标已存在时直接提示并返回，不加 `--force` 不会改动现有配置。
- **项目级**：`--install-mode project` 必须配 `--project`；生成后该目录会叠加在机器级配置之上（同名字段项目级覆盖机器级）。
- **下一步**：生成的配置带双角色（`dev_lead` / `test_lead`），核对后建议依次跑 `/tdd-check` → `/tdd-inspect` → `/tdd-automation`。

跑完后用中文汇报：

- 生成了哪份配置（路径 + `install_mode`）、是否因已存在而跳过。
- 双角色 `dev_lead` / `test_lead` 的初始范围（默认全空 = 全量，需自行分区否则两条任务会对同一会话重复恢复）。
- 若加了 `--force` 覆盖了既有配置，提醒用户之前的手改会丢失；建议先备份（`Copy-Item` 原配置）再覆盖。

**不要修改任何已有配置**；如需调整，给具体建议由用户决定。生成后如需核对，提示用户用 `/tdd-check`。
