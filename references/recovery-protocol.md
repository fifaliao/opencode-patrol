# 恢复协议与 429 供应商规则详解

## 一、会话状态判定

opencode 会话状态由三处信息综合判定（`patrol.py#classify_session` / `local_db.py`）：

| 字段 | 来源 | 说明 |
|---|---|---|
| `outcome` | HTTP `session.outcome` / 本地 `session_v2.idle_outcome` | 终态：`succeeded` / `failed` / `interrupted` / `completed` / `canceled` / `error` |
| `time.updated` / `time.idle` / `time.busy` | 会话 `time` 字段（毫秒） | 运行判定：`busy > idle` 或 `updated > idle + 1000ms` |
| `message.error` | 消息体（HTTP `m.error` / `m.info.error`；本地 `session_message.data.error`） | **真实错误只在消息体**，会话顶层无 error |

判定顺序（`classify_session`）：

```
1. 标题以 ↻resume: 开头        → recovered_child（跳过，防嵌套派生）
2. 近期有活动（< recent_window） → recent_terminal（跳过，防误伤运行中/刚恢复）
3. outcome == interrupted      → interrupted（可恢复）
4. outcome ∈ {failed, error}   → failed（读消息体错误分流）
5. outcome ∈ {succeeded,completed,canceled} → done（跳过）
6. 非终态 + 空闲 ≥ min_idle     → midwork（半途停下，可恢复）
7. 其余                         → recent_idle / stale（跳过）
```

### 错误分类（消息体文本，大小写不敏感）

| 分类 | 命中特征 | 处置 |
|---|---|---|
| 429/限流/日限额 | `429`、`rate limit`、`provider.free-limit`、`provider.rate-limit`、`quota`、`limited to`、`free messages`、`reset at` | **供应商规则** |
| 传输层/连接层故障 | `provider.transport` / `provider.error` / `provider.unknown` 且含 `timeout`/`timed out`/`cannot connect`/`ECONNREFUSED`/`connection reset`/`unexpected EOF`/`closed the connection` 等 | 原地恢复 |
| 模型不可用 | `provider.no-route`、`not available in your country`、`model is not available`、`model unavailable`、`no longer available`、`model has been retired` | 换链（排除当前） |

> **禁止按 role 过滤消息**：实测多条失败会话的 `role` 为 `None`，按 role 取错误会漏判 429。全量遍历取最后一条带 `error` 的消息。

## 二、冷却账本

`~/.config/opencode-patrol/model_cooldowns.json`：

```json
{
  "_nodes": {
    "<node>": {
      "<providerID>/<modelID>": {
        "cooldown_until": 1797650000.0,
        "cooldown_reason": "reset@12-20 00:00",
        "hit_at": "2026-12-19 10:42:00",
        "consecutive_failures": 2
      }
    }
  }
}
```

- 冷却**只延长不缩短**（同一模型多次命中取更晚解禁时间）。
- 按**节点**分块：不同节点各自遭遇 429 各自冷却。
- `--cooldowns` 列出生效中的冷却；`--clear-cooldowns` 清空。

## 三、429 恢复决策树

```
命中 429/限流
├─ 写冷却（reset@ → 该时刻；否则供应商 cooldown_until_next / cooldown_seconds；兜底 1h）
└─ 定策略（vendor_rules[provider].strategy，CLI 可覆盖）
   ├─ in_place              → 向原会话重发续做指令（当前模型）
   ├─ switch                → 换回退链下一档非冷却模型（parentID 派生子会话）
   └─ in_place_then_switch  → 首轮原地重试；恢复日志已有原地尝试 → 升级换链
       └─ 整链全冷却        → 降级暂停（记录最早解禁时间），下轮重试
```

### 换链（switch）实现要点

1. `fallback_chain` 取下一个**非冷却** + 该实例 `available_models()` **真实提供**的模型（读不到可用列表则按全可用）。
2. 优先 `POST /session {parentID: 原会话, model: 下一档}` 派生**继承父会话上下文**的子会话，发简短续做指令。
3. 派生失败（旧版本/字段不支持）→ 降级「新建会话 + 粘贴原任务指令」（取原会话末条 user 消息）。
4. 子会话标题 `↻resume: <原标题>`，并写恢复日志 `sessions[node|parent] = {child_sid, from_model, to_model}`。

## 四、防误伤机制

| 机制 | 作用 |
|---|---|
| 近窗保护（`recent_window_min`） | 近期有活动的会话一律不碰（运行中/刚恢复/刚结束） |
| 槽位（`concurrency_limit`） | 并发恢复上限，只计真正运行的非终态会话 |
| 恢复日志（journal） | 已派生的父会话跳过；子会话标题前缀再跳过（防无限嵌套） |
| 原地卡死守卫 | 连续 N 次原地恢复消息数无增长 → 疑似卡死，转人工 |

## 五、本地 vs 远程后端

| 后端 | 实现 | 巡检 | 恢复 |
|---|---|---|---|
| 本地 SQLite | `local_db.py`（stdlib `sqlite3`，`mode=ro`） | ✅ 零依赖 | ❌（只读） |
| HTTP API | `opencode_client.py`（stdlib `urllib`） | ✅ | ✅ |

本地节点同时配置 `local_db_path` 与 `base_url` 时：**巡检优先 SQLite**（快、免网络），**恢复走 HTTP**（若 API 可用）；API 不可用（Rune web 壳返回 HTML）时恢复降级为只读上报。

## 六、opencode HTTP API 契约（参考）

```
GET  /global/health                 -> {healthy, version}
GET  /session?limit=&offset=        -> {data: Session[]}     # 默认 50，单页硬上限 200
GET  /session/:id                   -> Session
GET  /session/:id/message           -> [{info, parts}]       # 默认 50，?limit 上限 200
POST /session {parentID?, model?, location?} -> {id}
POST /session/:id/prompt {text}     -> 入队即返回（异步）
POST /session/:id/abort             -> bool
GET  /model                         -> ModelInfo[]
```

认证：HTTP Basic（用户名 `opencode`，密码 = `OPENCODE_SERVER_PASSWORD`）。前缀根路径与 `/api` 自动探测。

## 七、workbuddy 任务联动（只读账本）

巡检/恢复除了 opencode 节点会话，还自动关联 **workbuddy 任务账本**（tdd-orchestrator 系列 `<项目>/.workbuddy/tasks.json`）：

- **发现**：用会话 `location.directory` 向上反查（默认 2 级）；`workbuddy.discover_roots` 可额外限深扫描。账本 `session` 字段 → opencode 会话 id。
- **关联**：会话挂 `workbuddy` 元信息（`task_id` / `tdd_key` / `tdd_stage` / `status` / `label` / `project`）。
- **恢复**：任务关联会话走同一分类/恢复流程；续做指令带任务上下文；任务已收口（`done`/`superseded`/`canceled`…）的会话默认跳过（`--force` 覆盖）。
- **只读纪律**：只读 `tasks.json` / `.tdd/config.json`，绝不写账本、不派发任务。

```
--inspect                      # 末尾「◆ workbuddy 任务账本」段
--inspect --json               # workbuddy 段 + nodes[].sessions[].workbuddy
--patrol --workbuddy           # 只处理任务关联会话
--patrol --no-workbuddy        # 关闭发现
```
