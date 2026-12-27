# 自主任务分派智能体能力补全（P1–P5）实现计划

> **面向 AI 代理的工作者：** 必需子技能：使用 superpowers:executing-plans 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法来跟踪进度。

**目标：** 把 opencode-tdd 从「会话恢复 + 手工派发」补全为「自动分派 + 内容验证 + 拆解 + 日志自我完善」的自主任务分派智能体，并把 `--push` 与自我完善接进定时任务（三类 cron：会话状态 / 任务分派 / 自我完善）。

**架构：** 4 个独立任务，全部保持零第三方依赖（stdlib only），不碰 workbuddy 只读纪律与既有通过断言（守卫）。改动集中在 `scripts/patrol.py` / `scripts/task_queue.py` / `tests/test_patrol.py` / 文档。

**技术栈：** Python 3 stdlib（json/os/sys/argparse/time），mock HTTP server 测试。

---

## 任务 1：定时任务编排补齐（P1 + P5）

**文件：**
- 修改：`scripts/patrol.py`（`_automation_command` ≈1934、`cmd_print_automation` ≈1943、`build_default_config` automation 段 ≈1879、CLI 参数组 ≈2250）
- 修改：`tests/test_patrol.py`（新增组 38）
- 修改：`config.example.json`、`SKILL.md`、`references/changelog.md`

**目标：** `--print-automation` 支持 `--automation-mode {patrol,push,both}`（默认 `both`），把 `--push` 接进定时任务；`cfg.automation` 增 `mode` / `push_task_dir`。

- [ ] **步骤 1：写失败测试（组 38）**

```python
def test_print_automation_modes():
    section("38. --print-automation 模式扩展（patrol/push/both）")
    d = fresh_dir()
    cfg = make_cfg(d)
    cfg["automation"] = {"enabled": True, "schedule": "0 */2 * * *",
                         "roles": ["dev_lead"], "mode": "both", "push_task_dir": "docs/tdd"}
    cfgp = write_cfg(d, cfg)
    for mode, want_patrol, want_push in [("patrol", True, False), ("push", False, True), ("both", True, True)]:
        rc, out = run_patrol(cfgp, ["--print-automation", "--automation-mode", mode])
        check("模式 %s 返回 0" % mode, rc == 0, rc)
        check("模式 %s 命令含 --patrol" % mode, ("--patrol" in out) == want_patrol, out)
        check("模式 %s 命令含 --push" % mode, ("--push" in out) == want_push, out)
    rc, out = run_patrol(cfgp, ["--print-automation"])
    check("默认 both 同时含 --patrol 与 --push", "--patrol" in out and "--push" in out, out)
```

- [ ] **步骤 2：运行确认失败** —— 运行 `$env:PYTHONIOENCODING='utf-8'; python tests/test_patrol.py`，预期组 38 FAIL（`--automation-mode` 未识别）。
- [ ] **步骤 3：实现**

`scripts/patrol.py` `_automation_command` 替换为：

```python
def _automation_command(role_name, project_dir, mode="both", task_dir=""):
    """生成 automation 任务的 shell 命令（绝对路径 + 角色/项目/模式参数）。

    mode: patrol=只恢复；push=只派发；both=先恢复再派发（默认）。
    task_dir: --push 的账本目录（cfg.automation.push_task_dir）。
    """
    script = os.path.join(_HERE, "patrol.py")
    base = 'python "%s"' % script
    role_opt = ' --role %s' % role_name
    if project_dir:
        role_opt += ' --project "%s"' % _expand(project_dir)
    parts = []
    if mode in ("patrol", "both"):
        parts.append(base + ' --patrol' + role_opt)
    if mode in ("push", "both"):
        push_cmd = base + ' --push' + role_opt
        if task_dir:
            push_cmd += ' --task-dir "%s"' % _expand(task_dir)
        parts.append(push_cmd)
    return " ; ".join(parts)
```

`cmd_print_automation` 内 `schedule` 后加：

```python
    mode = opts.get("automation_mode") or (cfg.automation.get("mode") if cfg else "") or "both"
    task_dir = opts.get("push_task_dir") or (cfg.automation.get("push_task_dir") if cfg else "") or ""
```

specs 追加改名为 `"opencode-tdd:%s:%s（%s）" % (mode, rn, role.get("name") or rn)`，`command=_automation_command(rn, project_dir, mode, task_dir)`。

`build_default_config` automation 段改为：

```python
        "automation": {
            "enabled": True,
            "schedule": DEFAULT_AUTOMATION_SCHEDULE,
            "roles": ["dev_lead", "test_lead"],
            "mode": "both",
            "push_task_dir": "",
        },
```

CLI 参数组（`--print-automation` 附近）加：

```python
    g.add_argument("--automation-mode", choices=["patrol", "push", "both"], default="both",
                   help="automation 任务模式（默认 both：先恢复再派发）")
    g.add_argument("--push-task-dir", default="",
                   help="automation --push 的账本目录（默认 cfg.automation.push_task_dir）")
```

`config.example.json` automation 段补 `"mode": "both", "push_task_dir": ""`。

- [ ] **步骤 4：运行确认通过**（组 38 PASS）
- [ ] **步骤 5：Commit** —— `feat(patrol): 定时任务补齐 --push 接入 + patrol/push/both 三模式`

## 任务 2：内容级任务验证（P2）

**文件：**
- 修改：`scripts/patrol.py`（新增 `_verify_task`；`cmd_push` 收结果 `succeeded` 分支 ≈2098）
- 修改：`tests/test_patrol.py`（新增组 39）
- 修改：`SKILL.md`、`references/changelog.md`

**目标：** 任务可带 `verify`（`assert_contains` / `assert_absent`），收结果时经 HTTP 读会话消息做内容验证，写入 `task["verification"]`。

- [ ] **步骤 1：写失败测试（组 39）**

```python
def test_push_content_verification():
    section("39. --push 内容级验证（verify.assert_contains / assert_absent）")
    STATE.reset()
    STATE.sessions = [mk("ses_ver", "验证任务", "succeeded", AXON_DEEPSEEK)]
    STATE.messages = {"ses_ver": [msg_user("做登录"),
                                  {"info": {"role": "assistant"},
                                   "parts": [{"type": "text", "text": "已实现登录，测试通过"}]}]}
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    t_ok = task_queue.new_task("T_VOK", "验证", "p", owner_role="dev_lead")
    t_ok["verify"] = {"assert_contains": ["登录", "测试通过"], "assert_absent": ["失败"]}
    task_queue.transition(t_ok, "dispatched", dispatch_node="mock", dispatch_session="ses_ver")
    task_queue.save_tasks(ledger, [t_ok])
    args = patrol.build_parser().parse_args(["--push", "--task-dir", d, "--push-sync", "none"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()
    t2 = task_queue.load_tasks(ledger)[0]
    v = t2.get("verification") or {}
    check("验证已记录且通过", v.get("ok") is True, v)
    check("验证含通过明细", any("通过" in str(x) for x in (v.get("details") or [])), v)
    check("验证通过打印 [verify]", "[verify]" in out, out[-200:])

    STATE.reset()
    STATE.sessions = [mk("ses_ver2", "验证任务2", "succeeded", AXON_DEEPSEEK)]
    STATE.messages = {"ses_ver2": [msg_user("做"),
                                   {"info": {"role": "assistant"},
                                    "parts": [{"type": "text", "text": "实现完成但测试失败"}]}]}
    d2 = fresh_dir()
    cfgp2 = write_cfg(d2, make_cfg(d2))
    ledger2 = os.path.join(d2, "tasks.json")
    t_bad = task_queue.new_task("T_VBAD", "验证", "p", owner_role="dev_lead")
    t_bad["verify"] = {"assert_absent": ["失败"]}
    task_queue.transition(t_bad, "dispatched", dispatch_node="mock", dispatch_session="ses_ver2")
    task_queue.save_tasks(ledger2, [t_bad])
    args2 = patrol.build_parser().parse_args(["--push", "--task-dir", d2, "--push-sync", "none"])
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        patrol.cmd_push(patrol.Config(cfg2) if False else patrol.Config(read_json(cfgp2)), args2)
    t2b = task_queue.load_tasks(ledger2)[0]
    v2 = t2b.get("verification") or {}
    check("验证失败记录 ok=False", v2.get("ok") is False, v2)
    check("验证失败打印 [verify]", "[verify]" in buf2.getvalue(), buf2.getvalue()[-200:])
```

- [ ] **步骤 2：运行确认失败**
- [ ] **步骤 3：实现**

`scripts/patrol.py` 加：

```python
def _verify_task(task, cc, sid):
    """内容级验证（只走 HTTP，不碰工作节点文件系统）。

    task.verify = {"assert_contains": [...], "assert_absent": [...]}
    返回 (ok, details, text)。
    """
    spec = task.get("verify") or {}
    if not isinstance(spec, dict):
        return True, ["verify 非 dict，跳过"], ""
    msgs = []
    try:
        msgs = cc.list_messages(sid, limit=20)
    except Exception as e:
        return False, ["读取消息失败: %s" % str(e)[:80]], ""
    text = "\n".join(OpenCodeClient.extract_text(m) for m in msgs)
    details, ok = [], True
    for needle in spec.get("assert_contains") or []:
        if needle not in text:
            ok = False
            details.append("缺少: %s" % needle)
    for needle in spec.get("assert_absent") or []:
        if needle in text:
            ok = False
            details.append("不应出现: %s" % needle)
    if ok:
        details.append("验证通过")
    return ok, details, text[:200]
```

`cmd_push` 收结果 `succeeded/completed` 分支内（`if tq.record_worker_done(...): collected += 1` 后）加：

```python
                    if task.get("verify"):
                        vok, vdet, _vtext = _verify_task(task, cc, sid)
                        task["verification"] = {"ok": vok, "details": vdet, "at": now_m}
                        print("  [verify] %s %s" % (task.get("task_id"),
                              "通过" if vok else "失败: " + "; ".join(vdet)))
```

- [ ] **步骤 4：运行确认通过**
- [ ] **步骤 5：Commit** —— `feat(patrol): --push 内容级验证 verify.assert_contains/assert_absent`

## 任务 3：任务拆解与依赖（P3）

**文件：**
- 修改：`scripts/task_queue.py`（新增 `ready_tasks`）
- 修改：`scripts/patrol.py`（`cmd_decompose`、CLI `--decompose`、`cmd_push` 依赖门控）
- 修改：`tests/test_patrol.py`（新增组 40）
- 修改：`SKILL.md`、`references/changelog.md`

**目标：** `--decompose <spec.json>` 把 LLM 拆解产出的 JSON 规格导入账本（带 `depends_on`）；派发可选依赖门控（`ready` = 依赖全 done）。

- [ ] **步骤 1：写失败测试（组 40）**

```python
def test_decompose_and_dependency():
    section("40. --decompose 导入规格 + ready_tasks 依赖门控")
    # A) ready_tasks：依赖未满足不就绪
    ta = task_queue.new_task("A", "a", "p", owner_role="dev_lead")
    task_queue.transition(ta, "dispatched")
    task_queue.transition(ta, "done")
    tb = task_queue.new_task("B", "b", "p", owner_role="dev_lead")
    tb["depends_on"] = ["A"]
    tc = task_queue.new_task("C", "c", "p", owner_role="dev_lead")
    tc["depends_on"] = ["B"]
    ready = {t["task_id"] for t in task_queue.ready_tasks([ta, tb, tc])}
    check("ready_tasks：A/B 就绪、C 依赖未满足", ready == {"A", "B"}, ready)

    # B) --decompose 导入 JSON 规格
    d = fresh_dir()
    cfgp = write_cfg(d, make_cfg(d))
    spec = os.path.join(d, "spec.json")
    with open(spec, "w", encoding="utf-8") as f:
        json.dump({"tasks": [
            {"task_id": "D1", "title": "写测试", "prompt": "写单测", "owner_role": "dev_lead"},
            {"task_id": "D2", "title": "实现", "prompt": "实现", "owner_role": "dev_lead",
             "depends_on": ["D1"]},
        ]}, f, ensure_ascii=False)
    rc, out = run_patrol(cfgp, ["--decompose", spec, "--task-dir", d, "--push-sync", "none"])
    check("导入返回 0", rc == 0, rc)
    tasks = task_queue.load_tasks(os.path.join(d, "tasks.json"))
    ids = {t["task_id"] for t in tasks}
    check("导入两个任务", ids == {"D1", "D2"}, ids)
    d2t = next(t for t in tasks if t["task_id"] == "D2")
    check("依赖已写入", d2t.get("depends_on") == ["D1"], d2t)

    # C) 依赖门控：未满足依赖的 pending 不派发
    STATE.reset()
    d3 = fresh_dir()
    c3 = make_cfg(d3)
    c3["patrol"]["push_dependency_gating"] = True
    cfg3 = write_cfg(d3, c3)
    ledger3 = os.path.join(d3, "tasks.json")
    task_queue.save_tasks(ledger3, [ta, tb, tc])  # A done、B ready、C 依赖未满足
    args = patrol.build_parser().parse_args(["--push", "--task-dir", d3, "--push-sync", "none", "--role", "dev_lead"])
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        patrol.cmd_push(patrol.Config(cfg3), args)
    created = actions(STATE.log, "create_session")
    check("仅派发 B（C 依赖未满足不派）", len(created) == 1, created)
```

- [ ] **步骤 2：运行确认失败**
- [ ] **步骤 3：实现**

`scripts/task_queue.py` 加：

```python
def ready_tasks(tasks):
    """就绪任务 = status=="pending" 且依赖（depends_on）全部 done。"""
    by_id = {t.get("task_id"): t for t in tasks if isinstance(t, dict)}
    out = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if (t.get("status") or "") != "pending":
            continue
        deps = t.get("depends_on") or []
        if all((by_id.get(d) or {}).get("status") == "done" for d in deps):
            out.append(t)
    return out
```

`scripts/patrol.py` 加：

```python
def cmd_decompose(cfg, args):
    """从 JSON 规格导入任务（LLM 拆解产物）：--decompose <spec.json>。

    规格形如 {"tasks": [{task_id,title,prompt,owner_role,depends_on,...}]}。
    已存在的 task_id 跳过（幂等）。写入账本后按 --push-sync 提交。
    """
    spec_path = args.decompose
    if not spec_path or not os.path.exists(spec_path):
        print("❌ --decompose 需要存在的规格 JSON 路径")
        return 1
    try:
        with open(spec_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print("❌ 规格解析失败: %s" % e)
        return 1
    entries = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        print("❌ 规格须为 JSON 数组或含 tasks 数组")
        return 1
    task_dir = args.task_dir or getattr(cfg, "task_dir", "") or "docs/tdd"
    ledger = tq.ledger_path(task_dir)
    tasks = tq.load_tasks(ledger)
    existing = {t.get("task_id") for t in tasks}
    added = 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        tid = e.get("task_id") or e.get("id")
        if not tid or tid in existing:
            continue
        t = tq.new_task(tid, e.get("title") or tid, e.get("prompt") or "",
                        workdir=e.get("workdir"), agent=e.get("agent"),
                        model=e.get("model"), stage=e.get("stage"),
                        owner_role=e.get("owner_role"))
        if e.get("depends_on"):
            t["depends_on"] = e["depends_on"]
        tasks.append(t)
        existing.add(tid)
        added += 1
    tq.save_tasks(ledger, tasks)
    print("拆解导入 %d 个任务 | 账本 %s" % (added, os.path.basename(ledger)))
    return 0
```

`cmd_push` 里 `pending = tq.pending_for(tasks, args.role)` 之后加：

```python
    if cfg.patrol.get("push_dependency_gating", False):
        ready = {t["task_id"] for t in tq.ready_tasks(tasks)}
        pending = [t for t in pending if t["task_id"] in ready]
```

`build_default_config` patrol 段加 `"push_dependency_gating": False`；`config.example.json` patrol 段补同键。

CLI：`ap.add_argument("--decompose", default="", help="从 JSON 规格导入任务（LLM 拆解产物）")`；`main()` 在 `--push` 分发前加 `if args.decompose: return cmd_decompose(cfg, args)`。

- [ ] **步骤 4：运行确认通过**
- [ ] **步骤 5：Commit** —— `feat(patrol): --decompose 拆解导入 + depends_on 依赖门控`

## 任务 4：基于日志的自我完善（P4）

**文件：**
- 修改：`scripts/patrol.py`（`cmd_self_improve`、CLI `--self-improve`、`--report-file`）
- 修改：`tests/test_patrol.py`（新增组 41）
- 修改：`SKILL.md`、`references/changelog.md`

**目标：** `--self-improve` 读冷却账本 + journal + 派发账本，产出改进发现报告（默认只打印；`--report-file` 持久化）。**不改配置**（先建议后确认）。

- [ ] **步骤 1：写失败测试（组 41）**

```python
def test_self_improve_report():
    section("41. --self-improve 日志自我完善报告")
    d = fresh_dir()
    cd = {"_nodes": {"mock": {
        "axonhub/qwen": {"cooldown_until": time.time() + 3600, "cooldown_reason": "429"},
        "axonhub/glm-5": {"cooldown_until": time.time() + 3600, "cooldown_reason": "transport stall"},
    }}}
    with open(os.path.join(d, "cd.json"), "w", encoding="utf-8") as f:
        json.dump(cd, f)
    jr = {"sessions": {"p1": {"from_model": "axonhub/deepseek", "to_model": "axonhub/qwen", "node": "mock"}},
          "inplace": {}, "children": {}}
    with open(os.path.join(d, "jr.json"), "w", encoding="utf-8") as f:
        json.dump(jr, f)
    cfgp = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfgp, ["--self-improve"])
    check("返回 0", rc == 0, rc)
    check("发现节点多模型冷却", "mock" in out and "冷却" in out, out[-400:])
    check("发现换链记录", "换链" in out, out[-400:])
    rep = os.path.join(d, "report.md")
    rc2, out2 = run_patrol(cfgp, ["--self-improve", "--report-file", rep])
    check("报告文件已写", os.path.exists(rep)
          and "自我完善" in open(rep, encoding="utf-8").read(), rep)
```

- [ ] **步骤 2：运行确认失败**
- [ ] **步骤 3：实现**

`scripts/patrol.py` 加：

```python
def cmd_self_improve(cfg, args):
    """基于运行日志生成自我完善报告（只读，不改配置）。

    数据源：冷却账本（_nodes[node][model].cooldown_until/reason）、
    恢复日志（journal.sessions 换链记录）、派发账本（failed 达上限熔断）。
    """
    now = time.time()
    findings = []
    cd = load_cooldowns(cfg.cooldowns_file)
    nodes = cd.get("_nodes") or {}
    for node, blk in nodes.items():
        active = {k: v for k, v in (blk or {}).items() if cooldown_until_of(v) > now}
        if len(active) >= 2:
            reasons = sorted({str((v or {}).get("cooldown_reason") or "")
                              for v in active.values() if isinstance(v, dict)})
            findings.append("● %s：%d 个模型冷却中（%s）。建议检查连通性或调整 model_chain。"
                            % (node, len(active), "、".join(r for r in reasons if r) or "多次限流"))
    jr = load_journal(cfg.journal_file)
    sess = jr.get("sessions") or {}
    if sess:
        first = next(iter(sess.values()))
        findings.append("● 恢复日志：%d 次换链（如 %s→%s 于节点 %s）。"
                        % (len(sess), first.get("from_model", "?"),
                           first.get("to_model", "?"), first.get("node", "?")))
    ledger = tq.ledger_path(args.task_dir or getattr(cfg, "task_dir", "") or "docs/tdd")
    tasks = tq.load_tasks(ledger)
    cap = int(cfg.patrol.get("push_max_attempts") or 3)
    broke = [t for t in tasks if t.get("status") == "failed"
             and int(t.get("attempts") or 0) >= cap]
    if broke:
        findings.append("● %d 个任务熔断（failed 达上限 %d）：%s。建议人工复核 prompt/workdir。"
                        % (len(broke), cap,
                           "、".join(str(t.get("task_id") or "") for t in broke[:5])))
    report = "\n".join([
        "# opencode-tdd 自我完善报告", "",
        "时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"), "",
        "## 发现（只建议，不自动改配置）", ""] +
        (findings or ["（无异常，各项健康）"]) + [
        "", "> 由 --self-improve 生成；确认后手工改 config.json。"])
    print(report)
    if args.report_file:
        try:
            with open(args.report_file, "w", encoding="utf-8") as f:
                f.write(report)
        except Exception as e:
            print("[warn] 报告写入失败: %s" % e)
    return 0
```

CLI 加：

```python
    ap.add_argument("--self-improve", action="store_true",
                    help="基于运行日志生成自我完善报告（只读，不改配置）")
    ap.add_argument("--report-file", default="",
                    help="把自我完善报告写到文件（默认只打印）")
```

`main()` 分发（放在 `--decompose` 旁）：`if args.self_improve: return cmd_self_improve(cfg, args)`。

- [ ] **步骤 4：运行确认通过**
- [ ] **步骤 5：Commit** —— `feat(patrol): --self-improve 基于日志的自我完善报告`

---

## 自检

- **规格覆盖度**：P1（push 接定时）+P5（三类模式）→任务 1；P2（内容验证）→任务 2；P3（拆解/依赖）→任务 3；P4（日志自我完善）→任务 4。全覆盖。
- **占位符扫描**：无「待定/TODO/后续」；每步含实际代码。
- **类型一致性**：`_verify_task`/`ready_tasks`/`cmd_decompose`/`cmd_self_improve` 均在定义后使用；`cfg.cooldowns_file`/`cfg.journal_file`/`cfg.task_dir` 已确认存在；`tq.ledger_path`/`tq.new_task`/`tq.save_tasks`/`tq.load_tasks`/`tq.transition` 已确认；`OpenCodeClient.extract_text`/`cc.list_messages` 已确认。
