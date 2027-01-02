#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
patrol.py — opencode 会话巡检与中断恢复引擎（本地 + 远程，零第三方依赖）。

能力：
  --inspect        只读巡检：枚举全部节点会话，分类（运行中/完成/中断/失败/半途停下）
  --resume         恢复中断/失败/半途停下的会话（--dry-run 只读演练）
  --patrol         一轮完整巡检：inspect(分类) → 冷却回填 → resume
  --check-config   配置自检（节点可达性 / 本地 DB / 供应商规则）
  --cooldowns      查看/清理模型冷却账本
  --reset-journal  清空恢复日志（解除防重复守卫）

恢复策略：
  · interrupted / 半途停下 / 传输超时        → 原地恢复（同一会话重发续做指令，当前模型）
  · 429/限流/日限额（模型侧失败）             → 按「供应商规则」：当前模型原地恢复 或
                                                换回退链下一档模型（parentID 派生子会话继承上下文）
  · 模型不可用（no-route/退役）               → 换回退链（排除刚失败模型）

设计要点（移植自 tdd-orchestrator 实战口径）：
  · 错误只在消息体（m.error 或 m.info.error），且 role 可能为 None → 全量遍历取最后一条带 error 的
  · running 判定：time.busy > time.idle（终态 outcome 优先）
  · 冷却账本按节点分块；到期自动解禁
  · 防重复派生 journal + 子会话标题前缀（防无限嵌套）+ 原地恢复无增长卡死守卫
  · 并发槽位 + 单轮预算
"""

import argparse
import base64
import json
import os
import re
import sys
import time

# Windows 控制台 GBK 兜底
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from opencode_client import OpenCodeClient, OpenCodeError  # noqa: E402
from local_db import LocalDB, LocalDBError, TERMINAL_OUTCOMES  # noqa: E402
import workbuddy  # noqa: E402
import task_queue as tq  # noqa: E402

# ============================================================ 常量
CONFIG_HOME = os.path.join(os.path.expanduser("~"), ".config", "opencode-tdd")
DEFAULT_CONFIG = os.path.join(CONFIG_HOME, "config.json")
DEFAULT_COOLDOWNS = os.path.join(CONFIG_HOME, "model_cooldowns.json")
DEFAULT_JOURNAL = os.path.join(CONFIG_HOME, "recovery_journal.json")
PROJECT_CONFIG_DIRNAME = ".opencode-tdd"
DEFAULT_AUTOMATION_SCHEDULE = "0 */2 * * *"  # 每 2 小时整点（cron）
DEFAULT_ROLES = {
    "dev_lead": {"name": "研发负责人", "owner_id": "local",
                 "scope": {"nodes": [], "agents": [], "directories": []}},
    "test_lead": {"name": "测试负责人", "owner_id": "local",
                  "scope": {"nodes": [], "agents": [], "directories": []}},
}

_RATE_LIMIT_FALLBACK_SECONDS = 3600.0
_RESUME_INPLACE_MAX_STALL = 3
_TRANSPORT_INPLACE_MAX = 3  # 传输超时原地恢复连续失败上限，超过则换回退链模型
_RECENT_WINDOW_MIN = 10  # 终态 + 近 10 分钟有活动 → 保守判定仍在执行
RESUME_CHILD_PREFIX = "↻resume:"
# 子会话「完成」终态：父会话任务实际已由其派生子会话做完 → 父会话不再恢复。
# （subagent 完成/续做派生子成功都算「活干完了」；canceled 不算——未必做完。）
DONE_CHILD_OUTCOMES = ("succeeded", "completed")

_RATE_LIMIT_NEEDLES = (
    "429", "rate limit", "rate_limit", "ratelimit", "too many requests",
    "quota exceeded", "quota", "limited to", "limit reached", "free usage limit",
    "freeusagelimit", "provider.free-limit", "provider.rate-limit", "provider.quota",
    "provider.free-limit", "daily limit", "request limit",
)
_DAILY_LIMIT_NEEDLES = (
    "free messages", "used today's", "used today", "daily", "reset at",
)
_MODEL_UNAVAILABLE_NEEDLES = (
    "provider.no-route", "not available in your country", "model is not available",
    "model unavailable", "not available for your", "no longer available",
    "model has been retired",
)


# ============================================================ 通用工具
def _expand(path):
    return os.path.abspath(os.path.expanduser(path or ""))


def _expand_env(val):
    """展开字符串里的 ${ENV} 引用。"""
    if not isinstance(val, str):
        return val

    def rep(m):
        name = m.group(1)
        return os.environ.get(name, m.group(0))
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", rep, val)


def _is_placeholder(v):
    if not isinstance(v, str):
        return False
    s = v.strip()
    return ("<请填写" in s) or ("<your" in s) or s.endswith("/PORT") or s == "PORT"


# 节点 HTTP 超时（秒）。可按节点收紧（`nodes[].http_timeout` / `nodes[].short_timeout`）。
# 默认比客户端原始的 60s/12s 更紧：单个慢节点/挂掉的节点最多只能拖住巡检十几秒，
# 不会把一个每 10 分钟一次的自动化任务拖到超时（实测 etotem 302→https 断连时每请求可挂 ~60s）。
HTTP_TIMEOUT_DEFAULT = 15
HTTP_SHORT_TIMEOUT_DEFAULT = 6


def _http_timeout(spec):
    """节点级单次请求超时（秒）。"""
    try:
        v = int((spec or {}).get("http_timeout") or HTTP_TIMEOUT_DEFAULT)
        return v if v > 0 else HTTP_TIMEOUT_DEFAULT
    except Exception:
        return HTTP_TIMEOUT_DEFAULT


def _http_short_timeout(spec):
    """节点级健康检查 / 前缀探测超时（秒）。"""
    try:
        v = int((spec or {}).get("short_timeout") or HTTP_SHORT_TIMEOUT_DEFAULT)
        return v if v > 0 else HTTP_SHORT_TIMEOUT_DEFAULT
    except Exception:
        return HTTP_SHORT_TIMEOUT_DEFAULT


def _per_node_budget_secs(patrol_cfg, n_nodes, budget):
    """每节点时间份额（秒）：整轮预算 ÷ 启用节点数（下限 30s），
    可被 patrol.per_node_budget_secs 显式覆盖。防止会话巨多的节点独占整轮预算、
    把其它节点饿死到下一轮。"""
    try:
        v = float((patrol_cfg or {}).get("per_node_budget_secs") or 0)
        if v > 0:
            return v
    except Exception:
        pass
    try:
        b = float(budget)
    except Exception:
        b = 300.0
    return max(30.0, b / max(1, int(n_nodes or 1)))


def now_ms():
    return int(time.time() * 1000)


def _fmt_ts(ts):
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return "?"


# ============================================================ 错误分类
def is_rate_limit_error(err_text):
    et = str(err_text or "").lower()
    if not et:
        return False
    if any(n in et for n in _RATE_LIMIT_NEEDLES):
        return True
    return any(n in et for n in _DAILY_LIMIT_NEEDLES)


def is_model_unavailable_error(err_text):
    et = str(err_text or "").lower()
    return any(k in et for k in _MODEL_UNAVAILABLE_NEEDLES)


def is_transport_timeout_text(err_text):
    """传输层/连接层故障（网络抖动，可原地续做，非配额问题）。

    实测口径：真实 opencode DB 里的超时错误 type 是 ``provider.error``
    （如 "Provider response headers timed out after 60000ms"），并非总是
    ``provider.transport``；而 ``provider.transport`` 也会带连接类错误
    （如 "ECONNREFUSED: Unable to connect"）。因此认 provider.transport /
    provider.error，并以「超时/连接」关键词收敛，避免误判其它错误。
    """
    et = str(err_text or "").lower()
    if not et:
        return False
    timeout_needles = ("timed out", "timeout", "timedout")
    conn_needles = (
        "cannot connect", "unable to connect", "connection refused",
        "connection reset", "econnrefused", "econnreset", "econnaborted",
        "socket hang up", "network error", "getaddrinfo", "dns",
        "unexpected eof", "closed the connection",
    )
    if "provider.transport" in et:
        return any(n in et for n in timeout_needles) or any(n in et for n in conn_needles)
    if "provider.error" in et:
        return any(n in et for n in timeout_needles) or any(n in et for n in conn_needles)
    if "provider.unknown" in et:
        return any(n in et for n in conn_needles)
    return False


def is_model_side_failure(err_text):
    et = str(err_text or "").lower()
    if not et:
        return False
    needles = (
        "provider.free-limit", "freeusagelimit", "free usage limit",
        "provider.rate-limit", "rate-limit", "rate limit",
        "provider.quota", "quota exceeded", "429",
    ) + _MODEL_UNAVAILABLE_NEEDLES
    if any(k in et for k in needles):
        return True
    return is_rate_limit_error(err_text)


# ============================================================ 模型引用
def model_ref_from_str(s):
    """'providerID/modelID' -> {'providerID':..., 'id':...}；dict 原样归一。"""
    if isinstance(s, dict):
        if s.get("id"):
            return {"providerID": s.get("providerID") or "", "id": s["id"]}
        if s.get("modelID"):
            return {"providerID": s.get("providerID") or "", "id": s["modelID"]}
        return None
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    if "/" in s:
        prov, mid = s.split("/", 1)
        return {"providerID": prov, "id": mid}
    return {"providerID": "", "id": s}


def model_key(m):
    r = model_ref_from_str(m)
    if not r:
        return ""
    return "%s/%s" % (r.get("providerID") or "", r.get("id") or "")


def model_provider(m):
    r = model_ref_from_str(m)
    return (r.get("providerID") or "") if r else ""


def model_to_wire(m):
    """转成 opencode create_session model 信封 {providerID, id}。

    服务端建会话 API 期望 model 对象的键为 id（与模型目录返回的
    {"providerID","id"} 一致）；旧实现误用 modelID 键，导致 429 换链
    派生会话时 400 "Missing key at [model][id]"。
    """
    r = model_ref_from_str(m)
    if not r:
        return None
    return {"providerID": r.get("providerID") or "", "id": r.get("id") or ""}


# ============================================================ 时钟 / reset 解析
def parse_clock_next(hhmm, now):
    """下一个 HH:MM（本地时区，今天未到则今天，否则明天）。失败返回 None。"""
    try:
        h, mi = [int(x) for x in str(hhmm).split(":")[:2]]
    except Exception:
        return None
    lt = time.localtime(now)
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
    if base <= now:
        base += 24 * 3600
    return base


def parse_reset_at(err_text, now):
    """从错误文本抽取重置时间戳（Unix 秒）；解析失败返回 None。"""
    et = str(err_text or "")
    m = re.search(r"reset\s+(?:at|time)?[:\s]*([^\n.,;]+)", et, re.I)
    if not m:
        return None
    cand = m.group(1).strip().strip("\"'“”")
    ts = None
    try:
        from dateutil import parser as _dtp
        ts = _dtp.parse(cand, fuzzy=True).timestamp()
    except Exception:
        pass
    if ts is None and "T" in cand:
        try:
            import datetime as _dt
            ts = _dt.datetime.fromisoformat(cand).timestamp()
        except Exception:
            pass
    if ts is None:
        try:
            mm = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", cand, re.I)
            if mm:
                h, mi = int(mm.group(1)), int(mm.group(2))
                ap = (mm.group(3) or "").lower()
                if ap == "am" and h == 12:
                    h = 0
                elif ap == "pm" and h != 12:
                    h += 12
                ts = parse_clock_next("%02d:%02d" % (h, mi), now)
            else:
                hm = re.search(r"\b(\d{1,2})\s*(am|pm)\b", cand, re.I)
                if hm:
                    h = int(hm.group(1))
                    ap = hm.group(2).lower()
                    if ap == "am" and h == 12:
                        h = 0
                    elif ap == "pm" and h != 12:
                        h += 12
                    if 0 <= h <= 23:
                        ts = parse_clock_next("%02d:00" % h, now)
        except Exception:
            ts = None
    if ts is None:
        return None
    try:
        ts = float(ts)
    except Exception:
        return None
    if ts < now + 60.0:
        ts = now + 60.0
    if ts > now + 48 * 3600.0:
        ts = now + 48 * 3600.0
    return ts


def parse_rate_limit_window(err_text, now):
    """检测「短窗口限流」错误并返回重试时刻（Unix 秒）。

    与「日额度耗尽（reset 到次日，需长冷却）」不同，这类错误给出明确的
    短重试窗口，如：
      · 中文：'每 5 分钟可请求 1 次，请于 23:48:19 后重试'
      · 英文：'retry after 300 seconds' / 'try again in 5 minutes'
    返回 (retry_ts, reason)；识别不出短窗口返回 (None, None)。

    注意：某些报错同时含'今日额度已用完'与'每 N 分钟…请于…后重试'——
    这类是「额度耗尽降级为节流」而非硬停，应按短窗口处理（原地重试当前
    模型），避免被供应商 cooldown_until_next 误冷却到次日。
    """
    et = str(err_text or "")
    # 1) 中文显式重试时刻：'请于 HH:MM:SS 后重试'
    m = re.search(r"请于\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*后重试", et)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        s = int(m.group(3)) if m.group(3) else 0
        lt = time.localtime(now)
        base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, s, 0, 0, -1))
        if base <= now:
            base += 24 * 3600
        if base - now <= 2 * 3600:  # 只认 ≤2h 的短窗口
            return base, "限速-请于%02d:%02d后重试" % (h, mi)
    # 2) 中文窗口：'每 N 分钟可请求 1 次'
    m = re.search(r"每\s*(\d+)\s*分钟", et)
    if m:
        mins = int(m.group(1))
        return now + (mins + 1) * 60, "限速-每%d分钟1次" % mins
    # 3) 英文：'retry after N seconds' / 'try again in N minutes'
    m = re.search(r"(?:retry\s+after|try\s+again\s+in)\s+(\d+)\s*(seconds?|minutes?|secs?|mins?|s|m)\b", et, re.I)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        delta = n * 60 if (unit.startswith("min") or unit == "m") else n
        if delta <= 2 * 3600:
            return now + delta, "限速-retry after %d%s" % (n, unit)
    return None, None


# ============================================================ 冷却账本
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_cooldowns(path):
    d = _read_json(path, {})
    return d if isinstance(d, dict) else {}


def save_cooldowns(path, data):
    try:
        _atomic_write_json(path, data)
    except Exception as e:
        print("[warn] 冷却账本写入失败: %s" % e, file=sys.stderr)


def node_block(cooldowns, node=""):
    if not node:
        return cooldowns
    nodes = cooldowns.get("_nodes")
    if not isinstance(nodes, dict):
        nodes = {}
        cooldowns["_nodes"] = nodes
    blk = nodes.get(node)
    if not isinstance(blk, dict):
        blk = {}
        nodes[node] = blk
    return blk


def cooldown_until_of(rec):
    if isinstance(rec, dict):
        try:
            return float(rec.get("cooldown_until") or 0)
        except Exception:
            return 0.0
    try:
        return float(rec or 0)
    except Exception:
        return 0.0


def write_cooldown(cd, key, until, reason, now):
    prev = cd.get(key)
    prev_until = cooldown_until_of(prev)
    if prev_until and prev_until > until:
        until = prev_until  # 只延长不缩短
    rec = prev if isinstance(prev, dict) else {}
    rec.update({
        "cooldown_until": float(until),
        "cooldown_reason": reason,
        "hit_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "consecutive_failures": int(rec.get("consecutive_failures") or 0) + 1,
    })
    cd[key] = rec
    return rec


def cooldown_until(cooldowns, key):
    return cooldown_until_of((cooldowns or {}).get(key))


def is_model_cooled(cooldowns, m, now, node=""):
    """返回 (cooled, until_ts, reason)。"""
    key = model_key(m)
    if not key:
        return False, 0.0, ""
    cd = node_block(cooldowns, node)
    u = cooldown_until(cd, key)
    if u > now:
        rec = cd.get(key) or {}
        return True, u, str(rec.get("cooldown_reason") or "")
    return False, 0.0, ""


def earliest_unlock(cooldowns, refs, now, node=""):
    cd = node_block(cooldowns, node)
    earliest = 0.0
    for m in refs:
        u = cooldown_until(cd, model_key(m))
        if u and u > now:
            if earliest == 0.0 or u < earliest:
                earliest = u
    return earliest


# ============================================================ 恢复日志（journal）
def load_journal(path):
    d = _read_json(path, {})
    if not isinstance(d, dict):
        d = {}
    d.setdefault("sessions", {})
    d.setdefault("inplace", {})
    d.setdefault("children", {})
    return d


def save_journal(path, data):
    try:
        _atomic_write_json(path, data)
    except Exception as e:
        print("[warn] 恢复日志写入失败: %s" % e, file=sys.stderr)


# ============================================================ 配置 / 节点
class Config:
    def __init__(self, raw):
        self.raw = raw
        self.cooldowns_file = _expand(_expand_env(raw.get("cooldowns_file") or DEFAULT_COOLDOWNS))
        self.journal_file = _expand(_expand_env(raw.get("journal_file") or DEFAULT_JOURNAL))
        self.patrol = raw.get("patrol") or {}
        self.vendor_rules = raw.get("vendor_rules") or {}
        self.nodes = raw.get("nodes") or []
        self.global_model_chain = raw.get("global_model_chain") or []
        self.default_retry_in_place = bool(raw.get("default_retry_in_place", True))
        # 角色（研发负责人 / 测试负责人）与安装/自动化元信息
        self.roles = raw.get("roles") or {}
        self.install_mode = raw.get("install_mode") or "shared"
        self.project_root = raw.get("project_root") or ""
        self.automation = raw.get("automation") or {}
        # 需求 intake（--push 内嵌）：从 git 提交读新需求
        self.requirement_source = raw.get("requirement_source") or {}
        # workbuddy 任务账本自动发现（tdd-orchestrator 系列）
        self.workbuddy = raw.get("workbuddy") or {}
        # 任务账本目录（--push 用）
        self.task_dir = raw.get("task_dir")

    def node_spec(self, name):
        for n in self.nodes:
            if n.get("name") == name:
                return n
        return None

    def vendor_rule(self, provider):
        p = (provider or "").strip()
        if not p:
            return {}
        r = self.vendor_rules.get(p)
        if isinstance(r, dict):
            return r
        # providerID 大小写/别名容错
        for k, v in self.vendor_rules.items():
            if k.startswith("_"):
                continue
            if isinstance(v, dict) and k.lower() == p.lower():
                return v
        return {}

    def role_spec(self, name):
        """取角色定义（dev_lead / test_lead）；未知返回 {}。"""
        if not name:
            return {}
        r = self.roles.get(name)
        if isinstance(r, dict):
            return r
        for k, v in self.roles.items():
            if k.startswith("_"):
                continue
            if isinstance(v, dict) and k.lower() == str(name).lower():
                return v
        return {}


def _deep_merge(base, over):
    """字典深合并：over 覆盖 base（dict 递归、其余直接替换）。"""
    if not isinstance(base, dict) or not isinstance(over, dict):
        return over
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _merge_nodes(base_nodes, over_nodes):
    """按 name 合并节点列表：项目节点覆盖同名机器节点，新增则追加。"""
    if not isinstance(over_nodes, list):
        return base_nodes
    if not isinstance(base_nodes, list):
        return over_nodes
    by_name = {}
    order = []
    for n in base_nodes:
        if isinstance(n, dict) and n.get("name"):
            by_name[n["name"]] = n
            order.append(n["name"])
    for n in over_nodes:
        if not isinstance(n, dict):
            continue
        nm = n.get("name")
        if nm and nm in by_name:
            by_name[nm] = _deep_merge(by_name[nm], n)
        elif nm:
            by_name[nm] = n
            order.append(nm)
    return [by_name[nm] for nm in order]


def merge_config(machine, project):
    """机器级(共用) 与 项目级 配置合并：项目覆盖机器，nodes 按 name 合并。"""
    if not isinstance(project, dict) or not project:
        return machine
    out = dict(machine or {})
    for k, v in project.items():
        if k == "nodes":
            out["nodes"] = _merge_nodes(out.get("nodes"), v)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def project_config_path(project_dir):
    return os.path.join(_expand(project_dir), PROJECT_CONFIG_DIRNAME, "config.json")


def load_config(path=None, project_dir=None):
    """加载配置。

    path 缺省 → 机器级(共用) ~/.config/opencode-tdd/config.json。
    project_dir 给定 → 叠加 <project>/.opencode-tdd/config.json（项目自己用，
                       覆盖机器级；nodes 按 name 合并）。二者皆缺 → 报错并引导 --init。
    """
    machine_path = _expand(path or os.environ.get("OPENCODE_TDD_CONFIG") or DEFAULT_CONFIG)
    raw = _read_json(machine_path, None)
    if not isinstance(raw, dict):
        # 项目级优先：若机器级缺失但项目级存在，仍可用
        if project_dir:
            pj = _read_json(project_config_path(project_dir), None)
            if isinstance(pj, dict):
                raw = pj
                machine_path = project_config_path(project_dir)
        if not isinstance(raw, dict):
            raise SystemExit(
                "❌ 未找到配置: %s\n"
                "  首次使用请先初始化：\n"
                "    python patrol.py --init                       # 共用（全局）\n"
                "    python patrol.py --init --install-mode project --project <项目目录>\n"
                "  或把 config.example.json 复制到 %s 并填写本机真实值；\n"
                "  或用 --config <path> / 环境变量 OPENCODE_TDD_CONFIG 指定。" % (machine_path, DEFAULT_CONFIG)
            )
    if project_dir:
        pj = _read_json(project_config_path(project_dir), None)
        if isinstance(pj, dict):
            raw = merge_config(raw, pj)
            raw.setdefault("install_mode", "project")
            raw.setdefault("project_root", _expand(project_dir))
    cfg = Config(raw)
    cfg._path = machine_path
    # 近窗保护窗口可配置（默认 10 分钟）
    try:
        w = int((cfg.patrol or {}).get("recent_window_min") or 0)
        if w > 0:
            global _RECENT_WINDOW_MIN
            _RECENT_WINDOW_MIN = w
    except Exception:
        pass
    return cfg


class Node:
    """节点抽象：本地 SQLite 优先（只读巡检），HTTP 客户端用于恢复。"""

    def __init__(self, spec, cfg):
        self.spec = spec
        self.cfg = cfg
        self.name = spec.get("name") or "node"
        self.scope = spec.get("scope") or ("local" if spec.get("local_db_path") else "remote")
        self.notes = spec.get("notes") or ""
        self.concurrency_limit = int(spec.get("concurrency_limit") or 4)
        self.model_chain = spec.get("model_chain") or spec.get("fallback_chain") or []
        self.directory = spec.get("default_directory") or ""
        self._db = None
        self._db_error = ""
        self._cc = None
        self._cc_checked = False
        self._api_ok = None

        dbp = spec.get("local_db_path")
        if dbp:
            try:
                self._db = LocalDB(_expand_env(dbp))
            except LocalDBError as e:
                self._db_error = str(e)

        if self.scope == "local" and self._db is None:
            # 尝试默认本地 DB 位置
            for cand in (
                os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db"),
            ):
                if os.path.exists(cand):
                    try:
                        self._db = LocalDB(cand)
                        break
                    except LocalDBError:
                        pass

        if spec.get("enabled", True) and spec.get("base_url") and not _is_placeholder(spec.get("base_url")):
            self._cc = OpenCodeClient(
                base_url=_expand_env(spec["base_url"]),
                username=_expand_env(spec.get("username") or "opencode"),
                password=_expand_env(spec.get("password") or ""),
                api_version=spec.get("api_version") or "v2",
                default_directory=self.directory,
                timeout=_http_timeout(spec),
                short_timeout=_http_short_timeout(spec),
            )

    # ---- 连接状态 ----
    def api_available(self):
        """HTTP API 是否真正可用（返回 JSON 健康响应）。惰性判定一次。"""
        if self._cc is None:
            return False
        if self._api_ok is not None:
            return self._api_ok
        self._api_ok = False
        try:
            h = self._cc.health()
            if isinstance(h, dict):
                self._api_ok = True
            elif isinstance(h, str) and h.lstrip().startswith("<"):
                # Rune web 壳：根路径返回 HTML，不是 opencode API
                self._api_ok = False
        except Exception:
            self._api_ok = False
        return self._api_ok

    def has_inspection(self):
        return (self._db is not None) or self.api_available()

    # ---- 会话读取（巡检） ----
    def list_sessions(self, limit=1000, since_ms=0, deadline=None):
        if self._db is not None:
            return self._db.list_sessions(limit=limit, since_ms=since_ms)
        if self.api_available():
            cc = self._cc
            # 分页拿会话
            out = []
            seen = set()
            offset = 0
            page = min(max(limit, 1), 200)
            while True:
                if deadline is not None and time.time() > deadline:
                    break
                try:
                    data = cc.list_sessions(limit=page, offset=offset)
                except Exception:
                    break
                rows = (data.get("data") if isinstance(data, dict) else data) or []
                if not rows:
                    break
                for s in rows:
                    if not isinstance(s, dict) or not s.get("id") or s["id"] in seen:
                        continue
                    seen.add(s["id"])
                    out.append(s)
                if len(rows) < page or len(out) >= limit:
                    break
                offset += len(rows)
            return out[:limit]
        return []

    def session_error_text(self, sid, session=None):
        if self._db is not None:
            return self._db.session_error_text(sid)
        if self.api_available():
            return _http_error_text(self._cc, sid)
        return ""

    def session_status(self, sid):
        """返回会话实际运行状态：{"running": bool, ...}。

        HTTP 节点委托给 OpenCodeClient.session_status（会从 /session/status 或
        get_session 合成）；本地 SQLite 节点没有实时状态，返回 None（不跳过，
        保守地按 classify_session 结果处理，避免阻塞本地恢复）。
        """
        if self._db is not None:
            return None
        if self.api_available():
            try:
                return self._cc.session_status(sid)
            except Exception:
                return None
        return None

    def last_user_text(self, sid):
        if self._db is not None:
            return self._db.last_user_text(sid)
        if self.api_available():
            try:
                return _http_last_user_text(self._cc, sid)
            except Exception:
                return ""
        return ""

    def message_count(self, sid):
        if self._db is not None:
            return self._db.message_count(sid)
        if self.api_available():
            try:
                return len(self._cc.list_messages(sid, limit=200))
            except Exception:
                return 0
        return 0

    def available_models(self):
        if self.api_available():
            try:
                return self._cc.available_models() or set()
            except Exception:
                return set()
        return set()

    # ---- 恢复动作（需要 HTTP API） ----
    def cc(self):
        return self._cc

    def close(self):
        if self._db is not None:
            self._db.close()


# ---------- HTTP 消息直读辅助 ----------
def _http_messages(cc, sid):
    try:
        rows = cc.list_messages(sid, limit=200) or []
        if isinstance(rows, dict):
            rows = rows.get("data") or []
        return rows
    except Exception:
        return []


def _msg_error_of(m):
    if not isinstance(m, dict):
        return None
    e = m.get("error")
    if isinstance(e, dict) and e:
        return e
    info = m.get("info")
    if isinstance(info, dict):
        e = info.get("error")
        if isinstance(e, dict) and e:
            return e
    return None


def _http_error_text(cc, sid):
    last = None
    for m in _http_messages(cc, sid):
        e = _msg_error_of(m)
        if e:
            last = e
    if not last:
        return ""
    etype = str(last.get("type") or "")
    emsg = str(last.get("message") or "")
    return ("%s: %s" % (etype, emsg)).strip(": ").strip()


def _http_last_user_text(cc, sid, cap=4000):
    for m in reversed(_http_messages(cc, sid)):
        info = m.get("info") if isinstance(m.get("info"), dict) else m
        role = str(info.get("role") or info.get("type") or "").lower()
        if role != "user":
            continue
        txt = OpenCodeClient.extract_text(m).strip()
        if txt:
            return txt[:cap]
    return ""


# ============================================================ 会话状态判定
def _outcome_of(s):
    return str(s.get("outcome") or "").lower()


def _parent_id_of(s):
    """父会话 id：本地 DB 用 parent_id（snake_case），HTTP/mock 用 parentID（camelCase）。"""
    for k in ("parent_id", "parentID"):
        v = s.get(k)
        if v:
            return v
    return ""


def _time_of(s):
    t = s.get("time") or {}
    return t if isinstance(t, dict) else {}


def _ms_of(v):
    try:
        return int(v) if isinstance(v, (int, float)) else 0
    except Exception:
        return 0


def is_running(s):
    """运行信号（纯时间判定，供槽位计数）：time.busy>idle 或 updated>idle+1000。

    与 resume 主循环同口径：不因 outcome 终态短路——终态但近期有活动的会话
    可能刚恢复/刚结束（outcome 未回写），仍应保守计占并发位。
    """
    t = _time_of(s)
    upd, idle, busy = _ms_of(t.get("updated")), _ms_of(t.get("idle")), _ms_of(t.get("busy"))
    if busy and (not idle or busy > idle):
        return True
    if upd and idle and upd > idle + 1000:
        return True
    return False


def _recent_activity(s, now_m, window_min=None):
    """近窗保护：该会话最近 window_min 分钟内有活动（updated 晚于窗口起点）。

    任何「近期有活动」的会话一律不碰——可能是正在执行、刚恢复、或刚结束
    （outcome 未回写）。实证：当前正在运行巡检的会话 outcome 可能是陈旧的
    failed，若不以此保护会被误判为可恢复而原地重发指令。
    """
    w = (window_min or _RECENT_WINDOW_MIN) * 60 * 1000
    upd = _ms_of(_time_of(s).get("updated"))
    return bool(upd) and (now_m - upd) <= w


def occupies_slot(s, now_m):
    """会话是否仍占并发位：仅「非终态且正在运行」的会话占位。

    终态会话（failed/succeeded/interrupted…）已结束，不再占位——否则近期更新过
    时间戳的僵尸失败会话会把并发位全部占满、老失败会话永远排不上。近期终态会话
    已由 classify_session 的近窗保护单独跳过（不会被重复恢复），故无需在此计占。

    非终态但久无更新（超过 recent 窗口）的会话同样不占位：API 对于已实际结束的
    会话可能仍返回 status=busy 且不给 idle 时间戳，导致 is_running() 因 idle 缺失(0)
    而永久返回 True。实证：节点 248 存在 outcome="" / status=busy 但 updated 在 2 天前
    的会话，并发位被永久占满、新任务无法派发。
    """
    if _outcome_of(s) in TERMINAL_OUTCOMES:
        return False
    if not is_running(s):
        return False
    upd = _ms_of(_time_of(s).get("updated"))
    if upd and now_m - upd > _RECENT_WINDOW_MIN * 60 * 1000:
        return False
    return True


def classify_session(s, now_m, min_idle_ms, recent_ms):
    """返回 (kind, reason)。

    kind ∈ {running, recent_terminal, done, interrupted, failed, midwork, stale}
    """
    outcome = _outcome_of(s)
    upd = _ms_of(_time_of(s).get("updated"))
    title = s.get("title") or ""
    # 恢复派生的子会话：不二次恢复（防无限嵌套）
    if title.startswith(RESUME_CHILD_PREFIX):
        return "recovered_child", "恢复派生的子会话，跳过（防嵌套派生）"
    # 近窗保护：近期有活动的会话不碰（运行中 / 刚恢复 / 刚结束）
    if _recent_activity(s, now_m):
        return "recent_terminal", "近期有活动（可能运行中/刚结束），本轮跳过"
    if outcome == "interrupted":
        return "interrupted", "outcome=interrupted（可恢复中断）"
    if outcome == "failed" or outcome == "error":
        return "failed", "outcome=failed（失败待判定错误类型）"
    if outcome in ("succeeded", "completed", "canceled"):
        return "done", "已完成（%s）" % outcome
    # outcome 空 / 非终态：判断是否半途停下
    if not upd:
        return "stale", "无更新时间，跳过"
    if recent_ms and upd < (now_m - recent_ms):
        return "stale", "超出 recent 窗口（%s），跳过" % _fmt_ts(upd / 1000.0)
    idle_ms = (now_m - upd)
    if idle_ms >= min_idle_ms:
        return "midwork", "半途停下（空闲 %d 分钟）" % int(idle_ms / 60000)
    return "recent_idle", "刚停止（空闲 %d 分钟 < 阈值），下轮再看" % int(idle_ms / 60000)


# ============================================================ 续做指令
def build_resume_prompt(s, directory="", node_note="", wb_task=None):
    title = (s.get("title") or "")[:80]
    wb = wb_task if wb_task is not None else s.get("workbuddy")
    wb_line = ""
    if wb:
        line = workbuddy.wb_line(wb)
        if line:
            wb_line = "（workbuddy 任务：%s）\n" % line
    return (
        "你之前的工作「%s」被中断了。%s请继续把它做完：\n"
        "第一步先只读确认现状（git status --short、git log -5 --oneline、git diff --stat HEAD）；\n"
        "若已完成，确认已提交并 push（如适用）后简短汇报并停止；\n"
        "若未完成，接着上次停下的位置继续做完，完成后按需提交/汇报。\n"
        "工作目录：%s\n%s"
    ) % (title or "(未命名会话)", wb_line, directory or "(未知)", node_note or "")


# ============================================================ 角色范围
def role_scope_match(role, session, node_name):
    """会话是否属于该角色范围。

    scope.nodes / scope.agents / scope.directories 任一非空即启用该维度过滤，
    三个维度均为空 = 全量（单角色模式）。用于研发负责人 / 测试负责人分工，
    避免两个角色的自动化任务对同一会话重复恢复。
    """
    if not role:
        return True
    scope = role.get("scope") or {}
    nodes = scope.get("nodes") or []
    agents = scope.get("agents") or []
    dirs = scope.get("directories") or []
    wb_labels = scope.get("workbuddy_labels") or []
    wb_stages = scope.get("workbuddy_stages") or []
    if not (nodes or agents or dirs or wb_labels or wb_stages):
        return True
    if nodes and node_name not in nodes:
        return False
    if agents:
        ag = str(session.get("agent") or "").lower()
        if ag not in [str(a).lower() for a in agents]:
            return False
    if dirs:
        d = ""
        loc = session.get("location")
        if isinstance(loc, dict):
            d = loc.get("directory") or ""
        d = d or session.get("directory") or ""
        if not any(str(d).startswith(str(x)) for x in dirs):
            return False
    # workbuddy 任务维度（会话已挂 workbuddy 元信息时生效）
    wb = session.get("workbuddy") or {}
    if wb_labels:
        lab = str(wb.get("label") or "").lower()
        if lab not in [str(x).lower() for x in wb_labels]:
            return False
    if wb_stages:
        st = str(wb.get("tdd_stage") or "").upper()
        if st not in [str(x).upper() for x in wb_stages]:
            return False
    return True


# ============================================================ workbuddy 联动
def _workbuddy_enabled(cfg, opts):
    if opts.get("no_workbuddy"):
        return False
    return bool((cfg.workbuddy or {}).get("enabled", True))


# ============================================================ 恢复策略
class Patroller:
    def __init__(self, cfg, opts):
        self.cfg = cfg
        self.opts = opts
        self.cooldowns = load_cooldowns(cfg.cooldowns_file)
        self.journal = load_journal(cfg.journal_file)
        self.stats = {
            "sessions": 0, "resumed": 0, "switched": 0, "skipped": 0,
            "failed": 0, "degraded": 0,
        }
        self.p = cfg.patrol
        self.deadline = None            # 整轮（枚举+恢复）时间预算截止点，run() 内设置

    # ---------- 冷却账本 ----------
    def _save_cd(self):
        save_cooldowns(self.cfg.cooldowns_file, self.cooldowns)

    def _save_journal(self):
        save_journal(self.cfg.journal_file, self.journal)

    # ---------- 供应商规则 ----------
    def _rule_for(self, provider):
        return self.cfg.vendor_rule(provider)

    def _strategy(self, provider, rule):
        """决定 429 恢复策略：in_place | switch | in_place_then_switch。"""
        if self.opts.get("no_switch_model"):
            return "in_place"
        if self.opts.get("switch_only"):
            return "switch"
        st = rule.get("strategy")
        if st in ("in_place", "switch", "in_place_then_switch"):
            return st
        in_place_first = rule.get("in_place_first", self.cfg.default_retry_in_place)
        return "in_place_then_switch" if in_place_first else "switch"

    def _fallback_refs(self, node, provider, rule):
        """解析回退链为 Model.Ref 列表（裸模型名视为同 provider）。

        优先级：节点级 `model_chain`（机器级配置真源） > 供应商 `fallback_chain`
        > 全局 `global_model_chain`。节点链为空时才回退到后两者。
        """
        raw = (node.model_chain if node else None) or rule.get("fallback_chain")
        if not raw:
            raw = self.cfg.global_model_chain or []
        refs = []
        for item in raw:
            r = model_ref_from_str(item)
            if not r:
                continue
            if not r.get("providerID"):
                r["providerID"] = provider or ""
            refs.append(r)
        return refs

    def _cooldown_current(self, node, m_ref, err_text, rule, now):
        """给当前失败模型写冷却（按供应商规则 / reset 解析）。返回 until。"""
        provider = model_provider(m_ref)
        reset_ts = parse_reset_at(err_text or "", now)
        if reset_ts is not None:
            until = reset_ts
            reason = "reset@%s" % _fmt_ts(until)
        else:
            # 短窗口限流优先：如 deepseek「每 5 分钟 1 次，请于 HH:MM:SS 后重试」
            # 应只冷却到重试时刻（分钟级），而非供应商 cooldown_until_next（如 08:00）。
            win_ts, win_reason = parse_rate_limit_window(err_text or "", now)
            if win_ts is not None:
                until = win_ts
                reason = win_reason
            elif rule.get("cooldown_until_next"):
                until = parse_clock_next(rule["cooldown_until_next"], now) or (now + _RATE_LIMIT_FALLBACK_SECONDS)
                reason = "供应商规则(%s→%s)" % (provider or "default", rule["cooldown_until_next"])
            elif rule.get("cooldown_seconds"):
                until = now + float(rule["cooldown_seconds"])
                reason = "供应商规则(%s %ds)" % (provider or "default", int(float(rule["cooldown_seconds"])))
            else:
                until = now + _RATE_LIMIT_FALLBACK_SECONDS
                reason = "内置兜底(429/限流,1h)"
        cd = node_block(self.cooldowns, node.name)
        write_cooldown(cd, model_key(m_ref), until, reason, now)
        return until

    def _no_rate_limit_keys(self):
        """「不做 429 判断」的保底模型键集合（patrol.no_rate_limit_models，默认空=不豁免）。

        这些模型在回退链选择时永不因冷却被排除：即使整条链其它模型都 429 冷却，
        仍能落到保底模型，避免「整链全冷却 → degraded」。是否启用由配置显式声明。
        """
        raw = self.p.get("no_rate_limit_models") or []
        keys = set()
        for item in raw:
            r = model_ref_from_str(item)
            if r:
                keys.add(model_key(r))
        return keys

    def _next_fallback_model(self, node, provider, rule, now):
        """按回退链取下一个非冷却模型；整链全冷却返回 (None, earliest_until)。

        保底模型（no_rate_limit_models）跳过冷却判断——不做 429 判断，永远视为可用。
        """
        refs = self._fallback_refs(node, provider, rule)
        available = node.available_models()  # 空集=按全可用
        no_rl = self._no_rate_limit_keys()
        for ref in refs:
            # 保底模型：不做 429 判断，永不因冷却被排除
            if model_key(ref) in no_rl:
                return ref, 0.0
            cooled, _u, _r = is_model_cooled(self.cooldowns, ref, now, node=node.name)
            if cooled:
                continue
            if available:
                k1 = "%s/%s" % (ref.get("providerID") or "", ref.get("id") or "")
                k2 = "%s/%s" % (ref.get("providerID") or "", ref.get("id") or "")
                if k1 not in available and k2 not in available:
                    # 尝试模糊匹配（provider 前缀可能不同）
                    if not any(a.endswith("/" + (ref.get("id") or "")) for a in available):
                        continue
            return ref, 0.0
        return None, earliest_unlock(self.cooldowns, refs, now, node=node.name)

    # ---------- 动作：原地恢复 ----------
    def _resume_in_place(self, node, s, reason):
        sid = s.get("id") or ""
        title = (s.get("title") or "")[:40]
        directory = ((s.get("location") or {}).get("directory") if isinstance(s.get("location"), dict) else None) or s.get("directory") or ""
        jkey = "%s|%s" % (node.name, sid)
        inplace = self.journal.get("inplace") or {}
        prev = inplace.get(jkey)
        cur_msgs = node.message_count(sid)

        # 卡死守卫：连续 N 次无增长 → 转人工
        stalled = False
        if prev is not None and cur_msgs is not None and cur_msgs <= int(prev.get("msgs", 0) or 0):
            stalled = True

        if self.opts.get("dry_run"):
            if stalled and int(prev.get("attempts", 0) or 0) + 1 >= int(self.p.get("stall_attempts_max", _RESUME_INPLACE_MAX_STALL)):
                print("  [stall][dry-run] %s「%s」连续无增长，将跳过转人工" % (node.name, title))
                return False
            print("  [dry-run] 原地恢复 %s「%s」(%s) — %s" % (node.name, title, sid, reason))
            self.stats["resumed"] += 1
            return True

        if not node.api_available():
            print("  [report-only] %s「%s」(%s) 需恢复（%s），但本节点未暴露 HTTP API，无法自动恢复"
                  % (node.name, title, sid, reason))
            self.stats["skipped"] += 1
            return False

        if stalled and int(prev.get("attempts", 0) or 0) + 1 >= int(self.p.get("stall_attempts_max", _RESUME_INPLACE_MAX_STALL)):
            inplace[jkey] = {"attempts": int(prev.get("attempts", 0) or 0) + 1,
                             "msgs": cur_msgs if cur_msgs is not None else int(prev.get("msgs", 0) or 0),
                             "last_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "title": title, "node": node.name, "reason": reason[:120], "stalled": True,
                             "role": self.opts.get("role") or "",
                             "transport_attempts": int((prev or {}).get("transport_attempts", 0) or 0)}
            self.journal["inplace"] = inplace
            self._save_journal()
            print("  [stall] %s「%s」连续 %d 次原地恢复消息数无增长，疑似卡死，跳过并转人工"
                  % (node.name, title, int(inplace[jkey]["attempts"])))
            self.stats["skipped"] += 1
            return False

        try:
            prompt = build_resume_prompt(s, directory)
            node.cc().send_prompt(sid, prompt)
            attempts = (int(prev.get("attempts", 0) or 0) + 1) if stalled else 1
            inplace[jkey] = {
                "attempts": attempts,
                "msgs": cur_msgs if cur_msgs is not None else (int(prev.get("msgs", -1)) if prev else -1),
                "last_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "title": title, "node": node.name, "reason": reason[:120],
                "role": self.opts.get("role") or "",
                "transport_attempts": int((prev or {}).get("transport_attempts", 0) or 0),
            }
            self.journal["inplace"] = inplace
            self._save_journal()
            print("  [ok] 原地恢复 %s「%s」(%s) — %s" % (node.name, title, sid, reason))
            self.stats["resumed"] += 1
            return True
        except Exception as e:
            print("  [err] 原地恢复失败 %s「%s」: %s %s" % (node.name, title, type(e).__name__, str(e)[:100]))
            self.stats["failed"] += 1
            return False

    # ---------- 动作：换回退链模型恢复 ----------
    def _switch_model(self, node, s, m_ref, err_text, rule, provider, now):
        """在原会话上直接换链恢复：不再派生子会话，直接向原会话发送续做指令。

        由于 opencode 会话模型在创建时已绑定，send_prompt 不改变会话模型。
        此处的“换链”含义为：在原会话上继续发送续做指令，并将模型切换
        记录到 journal（from_model → to_model），供后续恢复参考。
        """
        sid = s.get("id") or ""
        title = (s.get("title") or "")[:40]
        directory = ((s.get("location") or {}).get("directory") if isinstance(s.get("location"), dict) else None) or s.get("directory") or ""

        if not node.api_available():
            print("  [report-only] %s「%s」需换链恢复（429/%s），但本节点未暴露 HTTP API" % (node.name, title, provider or "?"))
            self.stats["skipped"] += 1
            return False

        # 若会话在 journal 已有换链记录，跳过（避免重复换链）——除非 --force
        jkey_parent = "%s|%s" % (node.name, sid)
        sessions_j = self.journal.get("sessions") or {}
        if jkey_parent in sessions_j and not self.opts.get("force"):
            prev = sessions_j[jkey_parent]
            print("  [skip] %s「%s」此前已换链（%s→%s），跳过"
                  % (node.name, title, prev.get("from_model", "?"), prev.get("to_model", "?")))
            self.stats["skipped"] += 1
            return False

        next_ref, earliest = self._next_fallback_model(node, provider, rule, now)
        if next_ref is None:
            print("  [degraded] %s「%s」整条回退链均处于冷却，降级暂停至 %s"
                  % (node.name, title, _fmt_ts(earliest) if earliest else "?"))
            self.stats["degraded"] += 1
            return False

        cc = node.cc()
        cont = self._continue_text(node, sid, title, directory)

        if self.opts.get("dry_run"):
            print("  [dry-run] 换链恢复（原会话） %s「%s」: %s → %s"
                  % (node.name, title, model_key(m_ref) or "?", model_key(next_ref)))
            self.stats["switched"] += 1
            return True

        # 直接在原会话上发送续做指令（不派生子会话）：先真正切换会话模型，再续做
        if hasattr(cc, "set_session_model"):
            try:
                cc.set_session_model(sid, next_ref)
            except Exception:
                pass  # 切换模型失败不阻塞续做（旧服务端可能无此接口）
        try:
            cc.send_prompt(sid, cont)
            print("  [ok] 换链恢复（原会话） %s「%s」: %s → %s"
                  % (node.name, title, model_key(m_ref) or "?", model_key(next_ref)))
        except Exception as e:
            print("  [err] 换链恢复失败 %s「%s」: %s" % (node.name, title, str(e)[:100]))
            self.stats["failed"] += 1
            return False

        # 记录 journal：该会话已换链（from_model → to_model）
        sessions_j[jkey_parent] = {
            "from_model": model_key(m_ref),
            "to_model": model_key(next_ref),
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "title": title, "node": node.name,
            "role": self.opts.get("role") or "",
        }
        self.journal["sessions"] = sessions_j
        self._save_journal()
        self.stats["switched"] += 1
        return True

    def _continue_text(self, node, sid, title, directory):
        """换链续做指令：优先粘贴原任务上下文，取不到用标题兜底。"""
        txt = node.last_user_text(sid)
        if txt:
            return ("继续完成下面这个任务（此前因模型限流中断，已切换到回退模型）：\n\n%s\n\n"
                    "请先只读确认现状（git status --short、git log -5 --oneline），接着上次进度完成，"
                    "完成后按需提交并汇报。" % txt[:4000])
        return build_resume_prompt({"title": title}, directory)

    # ---------- 处理单个会话 ----------
    def handle_session(self, node, s, now, free_slots, done_parents=None):
        sid = s.get("id") or ""
        title = (s.get("title") or "")[:40]
        done_parents = done_parents or set()
        # 任务已由其派生子会话完成（子会话 succeeded/completed）→ 父会话判 done。
        # 该判定基于会话树（DB 事实），不经 journal，故不受 --force / --reset-journal 影响：
        # 恢复它没有意义（工作已完成），只会拿父会话的旧模型再撞一次。
        if sid in done_parents:
            if self.opts.get("explain"):
                print("  [skip] %s「%s」任务已由其派生子会话完成，跳过恢复"
                      % (node.name, title))
            self.stats["skipped"] += 1
            return
        kind, reason = classify_session(
            s, now * 1000,
            int(self.p.get("min_idle_minutes", 15)) * 60000,
            int(float(self.p.get("recent_hours", 12.0)) * 3600 * 1000),
        )
        if kind in ("running", "recent_terminal", "done", "recovered_child", "recent_idle", "stale"):
            if self.opts.get("explain") and kind in ("recovered_child", "recent_terminal", "stale"):
                print("  [skip] %s「%s」%s" % (node.name, title, reason))
            return

        if free_slots <= 0:
            print("  [slot] %s「%s」无空闲并发位，跳过（%s）" % (node.name, title, reason))
            self.stats["skipped"] += 1
            return

        # 实际运行状态守卫：避免对正在执行中的会话重复恢复
        # session_status 的 running 字段比 list_sessions 的 time 字段更准确。
        # 实测：本机会话 ses_d45c39c9effeQVttrxz2pk0NEe 实际 running=true，但 classify_session
        # 因 time 字段缺 idle 且 updated 超过 15 分钟，误判为 midwork，会尝试原地恢复一个
        # 仍在执行的会话。此处在恢复前核实实际状态，running=true 则跳过。
        if kind in ("interrupted", "midwork", "failed"):
            try:
                st = node.session_status(sid) or {}
                if st.get("running"):
                    if self.opts.get("explain"):
                        print("  [skip] %s「%s」实际仍在运行（running=true），本轮跳过恢复" % (node.name, title))
                    self.stats["skipped"] += 1
                    return
            except Exception:
                # 查询状态失败时，保守地按原逻辑继续（不阻塞恢复）
                pass
            # 清理卡死的挂起/未收尾状态（本机 SQLite 可写）：否则新 prompt 只进收件箱
            # 显示“待发送”，永远不会真正开始执行。
            if node._db is not None and not self.opts.get("dry_run"):
                try:
                    if node._db.unstick_stale_session(sid):
                        if self.opts.get("explain"):
                            print("  [unstick] %s「%s」清理残留挂起状态/未完成消息后恢复" % (node.name, title))
                except Exception:
                    pass

        # 1) interrupted / midwork → 原地恢复
        if kind in ("interrupted", "midwork"):
            self._resume_in_place(node, s, reason)
            return

        # 2) failed → 按错误类型分流
        if kind == "failed":
            err_text = node.session_error_text(sid, s) or ""
            m_ref = model_ref_from_str(s.get("model")) if s.get("model") else None
            provider = model_provider(m_ref)

            # 2a) 传输层/连接层故障 → 原地恢复；同一会话同模型连续传输超时超过阈值后，
            #     不再原地重试（原地恢复不换模型，会话会一直卡在坏模型上），改换回退链。
            if is_transport_timeout_text(err_text):
                rule = self._rule_for(provider)
                jkey = "%s|%s" % (node.name, sid)
                inplace = self.journal.get("inplace") or {}
                prev = inplace.get(jkey) or {}
                fails = int(prev.get("transport_attempts", 0) or 0)
                max_fails = int(self.p.get("transport_stall_attempts_max", _TRANSPORT_INPLACE_MAX))
                # 保底模型（no_rate_limit_models）不冷却、不换链：直接原地恢复并重置计数
                if m_ref is not None and model_key(m_ref) in self._no_rate_limit_keys():
                    if not self.opts.get("dry_run"):
                        inplace[jkey] = dict(prev, transport_attempts=0)
                        self.journal["inplace"] = inplace
                        self._save_journal()
                    self._resume_in_place(node, s, "传输层故障(保底模型不冷却，直接原地续做): " + err_text[:60])
                    return
                if max_fails > 0 and fails >= max_fails:
                    print("  [transport] %s「%s」连续 %d 次原地恢复仍传输超时，换回退链模型（不再原地重试同一模型）"
                          % (node.name, title, fails))
                    # 排除当前失败模型，避免回退链又选到同一个坏模型（同「模型不可用」处置）
                    if m_ref is not None:
                        cd = node_block(self.cooldowns, node.name)
                        write_cooldown(cd, model_key(m_ref), now + _RATE_LIMIT_FALLBACK_SECONDS,
                                       "传输超时连续失败(排除)", now)
                        self._save_cd()
                    self._switch_model(node, s, m_ref, err_text, rule, provider, now)
                    return
                # 本次原地重试之前先累计一次跨轮计数（原地恢复成功后计数保留，下次仍超时再增）
                # dry-run 只读，不写盘
                if not self.opts.get("dry_run"):
                    inplace[jkey] = dict(prev, transport_attempts=fails + 1)
                    self.journal["inplace"] = inplace
                    self._save_journal()
                self._resume_in_place(node, s, "传输层故障(可原地续做，已原地重试 %d 次): " % fails + err_text[:60])
                return

            # 2b) 模型侧失败（429/限流/日限额/模型不可用）→ 按供应商规则处置
            if is_model_side_failure(err_text):
                rule = self._rule_for(provider)
                strategy = self._strategy(provider, rule)

                # 模型不可用（no-route 等）：模型侧不可恢复 → 直接换链，并排除当前模型
                if is_model_unavailable_error(err_text):
                    if m_ref is not None:
                        cd = node_block(self.cooldowns, node.name)
                        write_cooldown(cd, model_key(m_ref), now + _RATE_LIMIT_FALLBACK_SECONDS,
                                       "模型不可用(排除)", now)
                    self._save_cd()
                    print("  [429] %s「%s」模型不可用(%s)，换链..." % (node.name, title, provider or "?"))
                    self._switch_model(node, s, m_ref, err_text, rule, provider, now)
                    return

                # 429/限流/日限额：先给当前模型写冷却（按供应商规则 / reset 解析）
                if m_ref is not None:
                    until = self._cooldown_current(node, m_ref, err_text, rule, now)
                    self._save_cd()
                    print("  [429] %s「%s」模型 %s 冷却至 %s（%s）"
                          % (node.name, title, model_key(m_ref), _fmt_ts(until), rule.get("name") or provider or "-"))

                # 短窗口限流（如 deepseek「每 5 分钟 1 次，请于 HH:MM:SS 后重试」）：
                # 不换链，原地重试同一模型；除非供应商显式 strategy: switch。
                win_ts, win_reason = parse_rate_limit_window(err_text or "", now)
                if win_ts is not None and strategy != "switch":
                    self._resume_in_place(node, s, "限流-短窗口原地重试(%s): " % win_reason + err_text[:80])
                    return

                # 决定策略：原地重试当前模型 或 换回退链
                jkey = "%s|%s" % (node.name, sid)
                inplace = self.journal.get("inplace") or {}
                already_tried_inplace = jkey in inplace

                if strategy == "in_place":
                    self._resume_in_place(node, s, "限流-供应商规则=当前模型原地恢复: " + err_text[:80])
                    return
                if strategy == "in_place_then_switch" and not already_tried_inplace:
                    self._resume_in_place(node, s, "限流-先当前模型原地重试: " + err_text[:80])
                    return
                # switch（或 in_place_then_switch 且原地已试过）
                self._switch_model(node, s, m_ref, err_text, rule, provider, now)
                return

            # 2c) 无法识别的失败 → 原地恢复（带卡死守卫兜底）
            self._resume_in_place(node, s, "失败(未知错误类型,尝试原地恢复): " + (err_text[:60] or "no-error-text"))
            return

    # ---------- 巡检一轮 ----------
    def enabled_nodes(self):
        nodes = []
        for spec in self.cfg.nodes:
            if not spec.get("enabled", True):
                continue
            if self.opts.get("client") and spec.get("name") != self.opts["client"]:
                continue
            nodes.append(Node(spec, self.cfg))
        return nodes

    def run(self):
        now = time.time()
        budget = float(self.p.get("resume_budget_secs", 300))
        started = time.time()
        # 单轮预算是**整轮**（枚举 + 恢复）的总时间上限，不是每节点各一份：
        # 每节点各计一次会放大成「节点数 × 预算」，把每 10 分钟一次的自动化任务拖到超时。
        deadline = started + budget
        self.deadline = deadline
        role_name = self.opts.get("role") or ""
        role = self.cfg.role_spec(role_name) if role_name else {}
        if role_name:
            print("[role] %s（%s）范围过滤已启用" % (role_name, role.get("name") or "-"))
        since_hours = self.opts.get("since_hours")
        if since_hours is None:
            since_hours = self.p.get("since_hours", 0)
        since_ms = int(since_hours * 3600 * 1000) if since_hours and since_hours > 0 else 0
        limit_per_node = int(self.opts.get("limit") or self.p.get("session_enum_limit", 1000))

        # 每节点时间份额：避免某个会话巨多的节点独占整轮预算、把其它节点饿死到下一轮。
        # 缺省 = 整轮预算 / 启用节点数（下限 30s）；可用 patrol.per_node_budget_secs 覆盖。
        nodes = self.enabled_nodes()
        per_node = _per_node_budget_secs(self.p, len(nodes), budget)

        # 恢复：每节点处理
        for node in nodes:
            if time.time() > deadline:
                print("[budget] 已达单轮时间预算 %ds，停止本轮恢复（其余节点下轮再处理）" % int(budget))
                break
            node_start = time.time()
            if not node.has_inspection():
                print("[skip] 节点 %s 不可用（HTTP API 不可达%s）"
                      % (node.name, "，本地 DB: " + node._db_error if node._db_error else ""))
                continue
            try:
                sessions = node.list_sessions(limit=limit_per_node,
                                              since_ms=(now_ms() - since_ms) if since_ms else 0,
                                              deadline=deadline)
            except Exception as e:
                print("[skip] 节点 %s 枚举失败: %s" % (node.name, str(e)[:100]))
                continue
            # workbuddy 任务账本自动发现 + 会话关联
            if _workbuddy_enabled(self.cfg, self.opts):
                wb_index, wb_info = workbuddy.discover(self.cfg, sessions)
                workbuddy.annotate_sessions(sessions, wb_index)
                if self.opts.get("explain"):
                    print("[wb] %s 发现 %d 个账本 / %d 任务（关联会话 %d，在飞 %d）"
                          % (node.name, wb_info.get("ledger_count", 0),
                             wb_info.get("task_count", 0), wb_info.get("linked_sessions", 0),
                             wb_info.get("open_tasks", 0)))
            api_ok = node.api_available()
            # 任务已由其派生子会话完成（子会话 succeeded/completed）→ 父会话判 done。
            # 基于会话树（DB 事实 + 本次枚举），不依赖 journal：不受 --force / --reset-journal 影响。
            done_parents = set()
            if node._db is not None:
                done_parents |= node._db.done_child_parent_ids(DONE_CHILD_OUTCOMES)
            for s in sessions:
                cid = _parent_id_of(s)
                if cid and _outcome_of(s) in DONE_CHILD_OUTCOMES:
                    done_parents.add(cid)
            running = sum(1 for s in sessions if occupies_slot(s, now_ms()))
            real_free = max(0, node.concurrency_limit - running)
            # 恢复默认不受并发配置限制：只要有需要恢复的会话就恢复。
            # 可用 patrol.resume_ignore_concurrency=false 恢复「按并发位节流」旧行为。
            ignore_cc = bool(self.p.get("resume_ignore_concurrency", True))
            free = float("inf") if ignore_cc else real_free
            if self.opts.get("explain"):
                print("[scn] %s 会话 %d 条，运行 %d/%d（余 %d 位%s），API=%s"
                      % (node.name, len(sessions), running, node.concurrency_limit, real_free,
                         "，恢复不限并发" if ignore_cc else "",
                         "可用" if api_ok else "不可用(仅巡检)"))
                if done_parents:
                    print("  [scn] %s 有 %d 个父会话任务已由其派生子会话完成，本轮不恢复"
                          % (node.name, len(done_parents)))
            for s in sessions:
                if role_name and not role_scope_match(role, s, node.name):
                    continue
                if self.opts.get("workbuddy_only") and not s.get("workbuddy"):
                    continue
                wb = s.get("workbuddy")
                if wb and not wb.get("active") and not self.opts.get("force"):
                    if self.opts.get("explain"):
                        print("  [skip] %s「%s」workbuddy 任务已收口（%s），跳过"
                              % (node.name, (s.get("title") or "")[:30], wb.get("status") or "?"))
                    continue
                if time.time() > deadline:
                    break
                if time.time() - node_start > per_node:
                    print("[budget] 节点 %s 已达本节点分配 %ds，转下一节点（剩余会话下轮继续）"
                          % (node.name, int(per_node)))
                    break
                self.stats["sessions"] += 1
                try:
                    before = self.stats["resumed"] + self.stats["switched"]
                    self.handle_session(node, s, time.time(), free, done_parents)
                    after = self.stats["resumed"] + self.stats["switched"]
                    if after > before:
                        free -= 1
                except Exception as e:
                    print("  [err] 处理会话异常: %s" % str(e)[:120])
                    self.stats["failed"] += 1
            node.close()
        return self.stats


def _short_node(instance):
    """把派发实例名（pub-iwintrue / mes-local-45278 / lan-189）压成节点短名。"""
    s = str(instance or "")
    return s.rsplit("-", 1)[-1] if s else ""


def _extract_session_id(info):
    if isinstance(info, str):
        return ""
    if isinstance(info, dict):
        if info.get("id"):
            return info["id"]
        data = info.get("data")
        if isinstance(data, dict) and data.get("id"):
            return data["id"]
    return ""


# ============================================================ 只读巡检
def inspect_sessions(cfg, opts):
    now = time.time()
    now_m = int(now * 1000)
    min_idle_ms = int(cfg.patrol.get("min_idle_minutes", 15)) * 60000
    recent_ms = int(float(cfg.patrol.get("recent_hours", 12.0)) * 3600 * 1000)
    since_hours = opts.get("since_hours") if opts.get("since_hours") is not None else cfg.patrol.get("since_hours", 0)
    since_ms = int(since_hours * 3600 * 1000) if since_hours and since_hours > 0 else 0
    limit = int(opts.get("limit") or cfg.patrol.get("session_enum_limit", 1000))
    # 只读巡检同样受整轮时间预算约束，避免某个慢节点把巡检拖到自动化任务超时。
    inspect_deadline = now + float(cfg.patrol.get("inspect_budget_secs") or cfg.patrol.get("resume_budget_secs", 300))

    result = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "nodes": {}}
    wb_enabled = _workbuddy_enabled(cfg, opts)
    wb_ledger_info = []          # 各节点发现的账本摘要（去重展示）
    wb_paths = []                # 发现的账本路径（用于全局索引）
    all_session_ids = []         # 全部节点枚举到的会话 id（供 unresolved 判定）
    wb_by_node = {}              # node -> {linked, open_linked, pending}
    for spec in cfg.nodes:
        if not spec.get("enabled", True):
            continue
        if opts.get("client") and spec.get("name") != opts["client"]:
            continue
        node = Node(spec, cfg)
        if not node.has_inspection():
            result["nodes"][node.name] = {
                "reachable": False,
                "error": node._db_error or ("HTTP API 不可达" if node._cc else "未配置巡检来源"),
            }
            continue
        try:
            sessions = node.list_sessions(limit=limit, since_ms=(now_ms() - since_ms) if since_ms else 0,
                                          deadline=inspect_deadline)
        except Exception as e:
            result["nodes"][node.name] = {"reachable": False, "error": str(e)[:160]}
            node.close()
            continue
        # workbuddy 任务账本自动发现 + 会话关联
        wb_index = None
        wb_info = {"enabled": False, "ledger_count": 0, "task_count": 0,
                   "linked_sessions": 0, "open_tasks": 0}
        if wb_enabled:
            wb_index, wb_info = workbuddy.discover(cfg, sessions)
            workbuddy.annotate_sessions(sessions, wb_index)
            for lg in (wb_info.get("ledgers") or []):
                if lg not in wb_ledger_info:
                    wb_ledger_info.append(lg)
            for lp in (wb_info.get("ledger_paths") or []):
                rp = os.path.normcase(os.path.abspath(lp))
                if rp not in [os.path.normcase(os.path.abspath(x)) for x in wb_paths]:
                    wb_paths.append(lp)
            all_session_ids += [s.get("id") for s in sessions if s.get("id")]
        buckets = {}
        detail = []
        wb_linked = 0
        wb_pending = 0
        for s in sessions:
            kind, reason = classify_session(s, now_m, min_idle_ms, recent_ms)
            buckets[kind] = buckets.get(kind, 0) + 1
            wt = s.get("workbuddy") or {}
            if wt:
                wb_linked += 1
                if wt.get("active"):
                    wb_pending += 1
            if opts.get("workbuddy_only") and not wt:
                continue
            detail.append({
                "id": s.get("id"),
                "title": (s.get("title") or "")[:80],
                "outcome": _outcome_of(s),
                "model": model_key(s.get("model")) if s.get("model") else "",
                "updated": _fmt_ts(_ms_of(_time_of(s).get("updated")) / 1000.0) if _ms_of(_time_of(s).get("updated")) else "",
                "kind": kind,
                "reason": reason,
                "workbuddy": ({"task_id": wt.get("task_id"), "tdd_key": wt.get("tdd_key"),
                               "tdd_stage": wt.get("tdd_stage"), "status": wt.get("status"),
                               "project": wt.get("project"),
                               "dispatch_node": workbuddy.dispatch_node(wt),
                               "dispatched_at": wt.get("dispatched_at") or ""} if wt else None),
            })
        wb_by_node[node.name] = {"linked": wb_linked, "open_linked": wb_pending}
        result["nodes"][node.name] = {
            "reachable": True,
            "backend": "local-sqlite" if node._db else "http",
            "api_available": node.api_available(),
            "scope": node.scope,
            "total": len(sessions),
            "buckets": buckets,
            "workbuddy": {"linked": wb_linked, "open_linked": wb_pending},
            "sessions": detail,
        }
        node.close()

    # workbuddy 全局摘要
    wb_task_count = 0
    wb_open_tasks = 0
    unresolved = []
    if wb_enabled and wb_paths:
        gi = workbuddy.WorkbuddyIndex(wb_paths)
        wb_task_count = len(gi.tasks)
        wb_open_tasks = len(gi.active_tasks())
        unresolved = [
            {"task_id": t.get("task_id"), "tdd_key": t.get("tdd_key"),
             "tdd_stage": t.get("tdd_stage"), "status": t.get("status"),
             "session": t.get("session"), "project": t.get("project"),
             "dispatch_node": workbuddy.dispatch_node(t),
             "prev_dispatch_node": t.get("prev_dispatch_instance") or "",
             "dispatched_at": t.get("dispatched_at") or ""}
            for t in gi.unresolved_tasks(set(all_session_ids))
        ]
    result["workbuddy"] = {
        "enabled": wb_enabled,
        "ledger_count": len(wb_ledger_info),
        "ledgers": wb_ledger_info,
        "task_count": wb_task_count,
        "open_tasks": wb_open_tasks,
        "by_node": wb_by_node,
        "unresolved_tasks": unresolved,
    }

    # 输出
    if opts.get("json"):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print("═══ opencode 会话巡检 @ %s ═══" % result["generated_at"])
    for name, n in result["nodes"].items():
        if not n.get("reachable"):
            print("● %s: ❌ 不可达（%s）" % (name, n.get("error")))
            continue
        b = n.get("buckets") or {}
        print("● %s [%s] 共 %d 条 | 运行中 %d | 完成 %d | 中断 %d | 失败 %d | 半途停下 %d | 子会话 %d | 其他 %d"
              % (name, n.get("backend"),
                 n.get("total", 0),
                 b.get("running", 0) + b.get("recent_terminal", 0),
                 b.get("done", 0),
                 b.get("interrupted", 0),
                 b.get("failed", 0),
                 b.get("midwork", 0),
                 b.get("recovered_child", 0),
                 n.get("total", 0) - sum(b.values())))
        # 列出待恢复候选
        for d in n.get("sessions", []):
            if d["kind"] in ("interrupted", "failed", "midwork"):
                wb = d.get("workbuddy") or {}
                wb_tag = ""
                if wb:
                    dn = _short_node(wb.get("dispatch_node"))
                    wb_tag = " [wb:%s]%s%s" % (wb.get("task_id") or "?", wb.get("tdd_stage") or "",
                                               (" 派发→" + dn) if dn else "")
                print("   - [%s] %s「%s」model=%s %s%s"
                      % (d["kind"], d.get("id", ""), d["title"], d.get("model") or "?", d["reason"], wb_tag))

    # workbuddy 任务账本摘要
    wb = result.get("workbuddy") or {}
    if wb.get("enabled"):
        print("\n◆ workbuddy 任务账本：%d 个账本 | 任务 %d | 在飞 %d | 关联会话 %d"
              % (wb.get("ledger_count", 0), wb.get("task_count", 0),
                 wb.get("open_tasks", 0),
                 sum((v.get("linked") or 0) for v in (wb.get("by_node") or {}).values())))
        for lg in wb.get("ledgers") or []:
            print("   · 账本 %s（%s，%s）：%d 任务，关联会话 %d"
                  % (lg.get("ledger"), lg.get("project") or "?", lg.get("repo_root") or "?",
                     lg.get("tasks") or 0, lg.get("linked_sessions") or 0))
        un = wb.get("unresolved_tasks") or []
        if un:
            print("   ⚠ %d 个在飞任务的会话未在巡检范围内（可能被 --limit 截断或属其它节点）："
                  % len(un))
            for t in un[:8]:
                dn = _short_node(t.get("dispatch_node"))
                print("     - %s（%s · %s，会话 %s%s）"
                      % (t.get("task_id") or "?", t.get("tdd_key") or "?",
                         t.get("tdd_stage") or "?", t.get("session") or "?",
                         ("，派发节点 " + dn) if dn else ""))
        if opts.get("workbuddy_only"):
            print("   （--workbuddy：仅展示 workbuddy 关联会话）")
    return 0


# ============================================================ 配置自检
def check_config(cfg, opts):
    ok = True
    print("═══ opencode-tdd 配置自检 ═══")
    print("配置路径: %s" % getattr(cfg, "_path", "?"))
    print("冷却账本: %s" % cfg.cooldowns_file)
    print("恢复日志: %s" % cfg.journal_file)
    print("节点数: %d，供应商规则: %d 个"
          % (len([n for n in cfg.nodes if n.get("enabled", True)]),
             len([k for k in cfg.vendor_rules if not k.startswith("_")])))
    for spec in cfg.nodes:
        name = spec.get("name")
        if not spec.get("enabled", True):
            print("  ○ %s: 未启用（enabled=false）" % name)
            continue
        node = Node(spec, cfg)
        insp = node.has_inspection()
        api = node.api_available()
        flags = []
        if node._db is not None:
            flags.append("local-sqlite=OK")
        if api:
            flags.append("http-api=可用")
        elif node._cc is not None:
            flags.append("http-api=不可达/非API")
        if node._db_error:
            flags.append("db错误=" + node._db_error[:60])
        status = "✅" if insp else "❌"
        if not insp:
            ok = False
        print("  %s %s [%s] %s %s" % (status, name, node.scope, " ".join(flags), node.notes))
        print("     并发=%d | 模型链=%s" % (node.concurrency_limit,
              " → ".join(node.model_chain) if node.model_chain else "(未配置：用供应商链/全局链)"))
        node.close()
    # 供应商规则摘要
    for prov, r in cfg.vendor_rules.items():
        if prov.startswith("_") or not isinstance(r, dict):
            continue
        st = r.get("strategy") or ("in_place_then_switch" if r.get("in_place_first") else "switch")
        print("  · 供应商 %s: 策略=%s 冷却=%s 回退链=%s"
              % (prov, st,
                 r.get("cooldown_until_next") or (str(r.get("cooldown_seconds")) + "s" if r.get("cooldown_seconds") else "1h"),
                 " → ".join(r.get("fallback_chain") or [])))
    # workbuddy 任务发现
    wb_cfg = cfg.workbuddy or {}
    wb_on = wb_cfg.get("enabled", True)
    roots = wb_cfg.get("discover_roots") or []
    print("  %s workbuddy 任务发现: %s%s"
          % ("✅" if wb_on else "○", "已启用" if wb_on else "已禁用",
             (" | 扫描根 %d 个" % len(roots)) if roots else " | 会话目录反查(默认) + 可配 discover_roots"))
    print("结果: %s" % ("✅ 配置可用" if ok else "❌ 存在不可用节点"))
    return 0 if ok else 1


# ============================================================ 冷却账本 CLI
def cmd_cooldowns(cfg, opts):
    now = time.time()
    cooldowns = load_cooldowns(cfg.cooldowns_file)
    if opts.get("clear"):
        save_cooldowns(cfg.cooldowns_file, {})
        print("已清空冷却账本。")
        return 0
    print("═══ 模型冷却账本 @ %s ═══" % time.strftime("%Y-%m-%d %H:%M:%S"))
    nodes = cooldowns.get("_nodes")
    printed = False
    if isinstance(nodes, dict):
        for nname, blk in nodes.items():
            if not isinstance(blk, dict):
                continue
            for key, rec in blk.items():
                until = cooldown_until_of(rec)
                if until <= now:
                    continue
                printed = True
                reason = rec.get("cooldown_reason", "") if isinstance(rec, dict) else ""
                print("  ● %s / %s 冷却至 %s（剩 %d 分）— %s"
                      % (nname, key, _fmt_ts(until), int((until - now) / 60), reason))
    # 顶层平铺兼容
    for key, rec in cooldowns.items():
        if key == "_nodes":
            continue
        until = cooldown_until_of(rec)
        if until > now:
            printed = True
            reason = rec.get("cooldown_reason", "") if isinstance(rec, dict) else ""
            print("  ● (全局) %s 冷却至 %s — %s" % (key, _fmt_ts(until), reason))
    if not printed:
        print("  （当前无生效中的冷却）")
    return 0


# ============================================================ 首次初始化 / 自动化 / 角色
def _detect_local_db():
    cand = os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")
    return cand if os.path.exists(cand) else ""


def _detect_local_port():
    p = os.path.join(os.path.expanduser("~"), ".config", "opencode", "service.json")
    d = _read_json(p, {})
    try:
        port = int(d.get("port") or 0)
    except Exception:
        port = 0
    return port, (d.get("password") or "")


def build_default_config(install_mode, project_dir):
    """生成初始化配置骨架（本地节点自动探测 + 双角色 + automation 默认）。"""
    db = _detect_local_db()
    port, _pw = _detect_local_port()
    example = _read_json(os.path.join(_HERE, os.pardir, "config.example.json"), {})
    example_nodes = (example or {}).get("nodes") or []
    default_chain = (example_nodes[0].get("model_chain") or []) if example_nodes else []
    if db:
        nodes = [{
            "name": "local", "scope": "local", "enabled": True,
            "base_url": ("http://127.0.0.1:%d" % port) if port else "",
            "username": "opencode",
            "password": "${OPENCODE_SERVER_PASSWORD}" if port else "",
            "api_version": "v2", "concurrency_limit": 4, "local_db_path": db,
            "model_chain": list(default_chain),
            "notes": "本机 opencode（巡检走 SQLite；如需自动恢复请暴露 opencode serve HTTP API）",
        }]
    else:
        nodes = [{
            "name": "local", "scope": "local", "enabled": False,
            "base_url": "http://127.0.0.1:<端口>",
            "username": "opencode", "password": "${OPENCODE_SERVER_PASSWORD}",
            "api_version": "v2", "concurrency_limit": 4,
            "model_chain": list(default_chain),
            "local_db_path": "~/.local/share/opencode/opencode.db",
            "notes": "<请填写：本机 opencode 节点>",
        }]
    vendor_rules = (example or {}).get("vendor_rules") or {}
    return {
        "version": 1,
        "install_mode": install_mode,
        "project_root": _expand(project_dir) if project_dir else "",
        "cooldowns_file": "~/.config/opencode-tdd/model_cooldowns.json",
        "journal_file": "~/.config/opencode-tdd/recovery_journal.json",
        "nodes": nodes,
        "patrol": {"min_idle_minutes": 15, "recent_hours": 12.0, "since_hours": 0,
                   "session_enum_limit": 1000, "resume_budget_secs": 300,
                   "per_node_budget_secs": 0,
                   "recent_window_min": 10, "stall_attempts_max": 3,
                   "transport_stall_attempts_max": 3, "no_rate_limit_models": [],
                   "push_max_attempts": 3, "push_requeue_on_failed": True,
                   "push_worker_preamble": True, "push_dependency_gating": False},
        "roles": dict(DEFAULT_ROLES),
        "vendor_rules": vendor_rules,
        "global_model_chain": ["deepseek", "qwen", "glm-5"],
        "default_retry_in_place": True,
        "automation": {
            "enabled": True,
            "schedule": DEFAULT_AUTOMATION_SCHEDULE,
            "roles": ["dev_lead", "test_lead"],
            "mode": "both",
            "push_task_dir": "",
        },
        "requirement_source": {
            "enabled": False,
            "commit_pattern": "需求|feat\\(req\\)|requirement",
            "processed_subdir": "processed",
            "max_commits": 50,
        },
        "self_upgrade": {
            "check_on_run": True,
            "remote": "origin/main",
            "interval_secs": 3600,
            "auto_apply": True,
            "fetch_timeout": 15,
        },
        "workbuddy": {
            "enabled": True,
            "scan_session_dirs": True,
            "session_dir_up_levels": 2,
            "discover_roots": [],
            "max_depth": 3,
            "max_ledgers": 50,
        },
    }


def cmd_init(opts):
    install_mode = opts.get("install_mode") or "shared"
    project_dir = opts.get("project") or ""
    force = bool(opts.get("force"))
    if install_mode == "project":
        if not project_dir:
            print("❌ --install-mode project 需要 --project <项目目录>")
            return 1
        target = project_config_path(project_dir)
    else:
        target = DEFAULT_CONFIG
    print("═══ opencode-tdd 初始化（%s）═══"
          % ("共用（全局）" if install_mode == "shared" else "项目自己用"))
    if os.path.exists(target) and not force:
        print("配置已存在：%s" % target)
        print("如需覆盖请加 --force。")
        return 0
    cfg = build_default_config(install_mode, project_dir)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    _atomic_write_json(target, cfg)
    print("已生成配置：%s" % target)
    print("\n下一步：")
    print('  1) 核对配置：python patrol.py --config "%s" --check-config' % target)
    print('  2) 只读巡检：python patrol.py --config "%s" --inspect' % target)
    print("  3) 创建自动化任务：python patrol.py --print-automation（交给 automation 工具创建）")
    scopes_all = all(
        not (r.get("scope") or {}).get("nodes")
        and not (r.get("scope") or {}).get("agents")
        and not (r.get("scope") or {}).get("directories")
        and not (r.get("scope") or {}).get("workbuddy_labels")
        and not (r.get("scope") or {}).get("workbuddy_stages")
        for r in cfg["roles"].values()
    )
    if scopes_all:
        print("\n⚠️  两个角色 scope 均为全量：若同时启用自动化任务会对同一会话重复恢复。")
        print("   请在 roles.<role>.scope 用 nodes/agents/directories/workbuddy_labels/workbuddy_stages 分区，或只启用一个角色。")
    return 0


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


def cmd_print_automation(cfg, opts):
    schedule = (opts.get("schedule") or (cfg.automation.get("schedule") if cfg else "")
                or DEFAULT_AUTOMATION_SCHEDULE)
    project_dir = opts.get("project") or ""
    mode = opts.get("automation_mode") or (cfg.automation.get("mode") if cfg else "") or "both"
    task_dir = opts.get("push_task_dir") or (cfg.automation.get("push_task_dir") if cfg else "") or ""
    one = opts.get("role")
    if one:
        role_names = [one]
    else:
        role_names = (cfg.automation.get("roles") if cfg else None) \
            or (list(cfg.roles.keys()) if cfg and cfg.roles else ["dev_lead", "test_lead"])
    specs = []
    for rn in role_names:
        role = cfg.role_spec(rn) if cfg else {}
        specs.append({
            "name": "opencode-tdd:%s:%s（%s）" % (mode, rn, role.get("name") or rn),
            "trigger": {"type": "cron", "cron": schedule},
            "action": {"type": "shell", "command": _automation_command(rn, project_dir, mode, task_dir)},
            "timeout": "10 minutes",
        })
    print(json.dumps(specs, ensure_ascii=False, indent=2))
    print("\n把上面每个 spec 传给 opencode 的 automation 工具：tools.automation.create(spec)")
    print("（每个角色一个任务，命令已含 --role；--project 用于项目级安装）")
    if len(specs) > 1 and cfg is not None:
        # 直接按角色名检查 scope 是否全空
        empty_roles = []
        for rn in role_names:
            sc = (cfg.role_spec(rn).get("scope") or {})
            if not (sc.get("nodes") or sc.get("agents") or sc.get("directories")
                    or sc.get("workbuddy_labels") or sc.get("workbuddy_stages")):
                empty_roles.append(rn)
        if len(empty_roles) == len(role_names):
            print("\n⚠️  所选角色 scope 均为全量：多个任务会对同一会话重复恢复。")
            print("   请在 roles.<role>.scope 用 nodes/agents/directories/workbuddy_labels/workbuddy_stages 分区后再创建多角色任务。")
    return 0


def cmd_roles(cfg, opts):
    print("═══ 角色（研发负责人 / 测试负责人）═══")
    if not cfg.roles:
        print("  （配置中未定义 roles；运行 --init 生成，或手工添加 roles 段）")
        return 0
    for name, r in cfg.roles.items():
        if name.startswith("_"):
            continue
        scope = r.get("scope") or {}
        parts = []
        for k in ("nodes", "agents", "directories"):
            if scope.get(k):
                parts.append("%s=%s" % (k, ",".join(scope[k])))
        print("  ● %s（%s）owner=%s 范围=%s"
              % (name, r.get("name") or "-", r.get("owner_id") or "-", " ".join(parts) or "全量"))
    return 0


# ============================================================ 任务分发（--push）
def _is_conn_error(e):
    """节点连接层故障（ECONNREFUSED / 超时 / DNS）：OpenCodeError 且 code==0。

    借 Orca「没有可用 setup 就不要往那推」——一个节点连接失败后，本轮不再对
    它逐个任务重试（否则每个 pending 任务都要白撞一次）。
    """
    return isinstance(e, OpenCodeError) and int(getattr(e, "code", 0) or 0) == 0


def _current_dispatch_id(task):
    """任务当前派发的 dispatch_id；旧格式账本（无 dispatches）返回 None。"""
    rec = tq.current_dispatch(task)
    return rec.get("dispatch_id") if isinstance(rec, dict) else None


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


def build_push_prompt(task, cfg, dispatch_rec=None):
    """拼工作节点任务指令：任务 prompt + worker 契约前言（借 Orca Worker contract）。

    前言向 worker 声明 task_id / dispatch_id / 节点与「如何上报结局」，减少
    跨节点接力时的歧义。`patrol.push_worker_preamble=false` 可关闭（只发 prompt）。
    """
    body = (task.get("prompt") or "")
    if not cfg.patrol.get("push_worker_preamble", True):
        return body
    rec = dispatch_rec if isinstance(dispatch_rec, dict) else {}
    lines = [body.rstrip(), "", "---",
             "[opencode-tdd 派发契约]",
             "task_id: %s" % (task.get("task_id") or ""),
             "dispatch_id: %s" % (rec.get("dispatch_id") or ""),
             "node: %s" % (rec.get("node") or ""),
             "上报口径：干完了=succeeded（结果不佳把问题写进会话说明，别算失败）；",
             "没能干完（拿不到仓库 / 权限不足 / 依赖缺失）=failed。",
             "缺上下文需要人工决策时，在会话里写明问题与备选，不要卡在提问上等我。",
             "",
             "【分支与工作树规范（研发/测试负责人强制）】：",
             "1. 任务必须在临时分支内执行，分支名建议 `task/<task_id>` 或 `task/<issue_number>`；",
             "2. 完成后将临时分支合并到主分支（main/master/develop，以仓库实际为准）并提交；",
             "3. 验证（运行测试/编译/检查）必须在主分支上进行；",
             "4. 验证通过后，删除临时分支与关联的工作树（worktree），保持仓库干净。"]
    return "\n".join(lines)


def cmd_self_improve(cfg, args):
    """基于运行日志生成自我完善报告（只读，不改配置）。

    数据源：冷却账本（_nodes[node][model].cooldown_until/reason）、
    恢复日志（journal.sessions 换链记录）、派发账本（failed 达上限熔断）。
    产出「发现 → 建议」供人工确认后改 config.json（先建议后确认，不自动改）。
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
                            % (node, len(active),
                               "、".join(r for r in reasons if r) or "多次限流"))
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


def cmd_decompose(cfg, args):
    """从 JSON 规格导入任务（LLM 拆解产物）：--decompose <spec.json>。

    规格形如 {"tasks": [{task_id, title, prompt, owner_role, depends_on, ...}]}
    或直接为任务数组。已存在的 task_id 跳过（幂等）。写回账本（--push-sync
    none 时不提交 git）。任务拆解本身由带 LLM 的会话产出 JSON，本命令只做
    确定性导入，不内置模型调用。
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


# ============================================================ 需求 intake（--push 内嵌）
def _intake_prompt(req, role, artifact_rel):
    """拼 intake 会话指令：读本角色职责 + 需求文件 + 产物路径与格式。

    dev_lead → 任务拆分（产 {"tasks":[...]}）；test_lead → 用户场景+测试用例
    （产 {"scenarios":[...],"test_cases":[...]}）。产物由带 LLM 的会话写出并
    git 提交，--push 收结果时确定性导入（本函数不内置模型调用）。
    """
    files = (req.get("files") or [])[:30]
    flines = "\n".join("- " + f for f in files) or "-（提交未列出文件，请从提交信息判断）"
    is_dev = str(role).startswith("dev")
    if is_dev:
        what = "把需求拆分为可派发的子任务（任务拆分）"
        fmt = ('格式：{"tasks":[{"task_id","title","prompt","owner_role":"dev_lead",'
               '"depends_on":[...]}]}')
    else:
        what = "编写用户场景与测试用例（先场景后用例）"
        fmt = ('格式：{"scenarios":[{"id","title","steps","expected"}],"test_cases":'
               '[{"task_id","title","prompt","owner_role":"test_lead","depends_on":[...]}]}')
    return "\n".join([
        "你是 opencode-tdd 的 %s（%s）。检测到需求变更提交，请完成本角色 intake 工作。"
        % (role, "研发负责人" if is_dev else "测试负责人"),
        "提交信息：%s" % (req.get("msg") or ""),
        "提交涉及文件（需求内容以此为准）：",
        flines,
        "",
        "职责：%s。" % what,
        "把产物写入仓库内路径 %s（相对仓库根），%s" % (artifact_rel, fmt),
        "写完后 git add 该文件并 git commit（提交信息前缀 INTAKE:%s）。" % (req.get("short") or ""),
        "不要修改其它文件、不要运行测试或改动业务代码。",
    ])


def _intake_create(cfg, args, repo, tasks):
    """从 git 提交扫描新需求，为本角色建 intake 任务（幂等）。返回新建任务数。

    需求源 = git 提交历史；提交信息匹配 commit_pattern 即视为需求变更，需求
    内容 = 该提交变更的文件，需求目录从这些文件推导（不固定目录约定）。已处理
    需求有 <dir>/processed/<short>-<role>.json 标记，跳过。intake 任务走常规
    状态机（pending→dispatched→done），产物在收结果时导入派生任务。
    """
    rs = cfg.requirement_source or {}
    role = args.role
    if not role or not rs.get("enabled"):
        return 0
    sub = rs.get("processed_subdir") or "processed"
    pattern = rs.get("commit_pattern") or "需求"
    maxc = rs.get("max_commits") or 50
    existing = {t.get("task_id") for t in tasks}
    created = 0
    for req in tq.scan_requirement_commits(repo, pattern, maxc):
        key = (req["short"], role)
        # 需求目录从提交变更的文件推导（不固定 docs/requirements 约定）：
        # 产物/已处理标记放在这些文件所在的目录；已处理标记也按该目录读。
        req_dir = req.get("req_dir") or ""
        markers = tq.read_intake_markers(repo, req_dir, sub)
        if key in markers:
            continue
        tid = "INTAKE-%s-%s" % (req["short"], role)
        if tid in existing:
            continue
        artifact = "%s/artifacts/%s-%s.json" % (req_dir.strip("/"), req["short"], role)
        t = tq.new_task(tid, "[需求] %s" % (req.get("msg") or req["short"])[:80],
                        _intake_prompt(req, role, artifact),
                        workdir=repo, agent=None, model=None, stage=None,
                        owner_role=role)
        t["kind"] = "intake"
        t["intake"] = {
            "commit": req.get("commit"), "short": req["short"],
            "msg": req.get("msg"), "files": req.get("files") or [],
            "role": role, "artifact": artifact,
            "dir": req_dir, "processed_subdir": sub,
        }
        tasks.append(t)
        existing.add(tid)
        created += 1
        print("  [intake] 新需求 %s（%s）→ 建 %s 待派发" % (req["short"], role, tid))
    return created


def _intake_import(task, repo):
    """读 intake 产物 JSON，返回 (ok, entries, err)；entries 为可导入任务条目。

    产物由 worker 会话写入并 git 提交（--push 先 pull），此处只做确定性读取。
    """
    meta = task.get("intake") or {}
    art_rel = meta.get("artifact") or ""
    if not art_rel:
        return False, [], "缺产物路径"
    path = os.path.join(repo, art_rel)
    if not os.path.exists(path):
        return False, [], "产物不存在: %s" % art_rel
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return False, [], "产物解析失败: %s" % e
    if isinstance(data, dict):
        entries = data.get("test_cases") or data.get("tasks") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    entries = [e for e in entries if isinstance(e, dict) and (e.get("task_id") or e.get("id"))]
    if not entries:
        return False, [], "产物无有效任务条目"
    return True, entries, ""


def _intake_add_tasks(tasks, entries, default_owner, run_id=""):
    """把 intake 产物条目加成账本任务（幂等：已存在 task_id 跳过）。返回新增 task_id 列表。"""
    existing = {t.get("task_id") for t in tasks}
    added = []
    for e in entries:
        tid = e.get("task_id") or e.get("id")
        if not tid or tid in existing:
            continue
        t = tq.new_task(tid, e.get("title") or tid, e.get("prompt") or "",
                        workdir=e.get("workdir"), agent=e.get("agent"),
                        model=e.get("model"), stage=e.get("stage"),
                        owner_role=e.get("owner_role") or default_owner)
        if e.get("depends_on"):
            t["depends_on"] = e["depends_on"]
        if e.get("verify"):
            t["verify"] = e["verify"]
        if run_id:
            t["run_id"] = run_id
        tasks.append(t)
        existing.add(tid)
        added.append(tid)
    return added


def _intake_write_marker(task, repo, cfg, now_m, imported_ids):
    """写已处理标记（原子）+ git add。返回相对路径（供 --push 提交步骤一并 commit）。"""
    meta = task.get("intake") or {}
    rs = cfg.requirement_source or {}
    marker = {
        "commit": meta.get("commit"), "short": meta.get("short"),
        "role": meta.get("role"), "msg": meta.get("msg"),
        "files": meta.get("files") or [], "artifact": meta.get("artifact"),
        "imported": imported_ids or [], "task_id": task.get("task_id"),
        "processed_at": now_m,
    }
    return tq.write_intake_marker(repo, meta.get("dir") or "",
                                  meta.get("processed_subdir") or rs.get("processed_subdir") or "processed",
                                  marker)


def cmd_push(cfg, args):
    """主节点→工作节点任务分发。

    1. 定位账本目录（--task-dir > cfg.task_dir > "docs/tdd"）
    2. 按 push_sync 模式 git pull（失败仅告警）
    3. 加载任务账本（--push-file 给定时只读该文件）
    3.5 需求 intake（requirement_source.enabled）：git 提交读新需求 → 为本角色建
        intake 任务（pending→dispatched→done；产物在收结果时导入派生任务）
    4. pending_for(按 --role 过滤)——收结果之前先取，失败回 ready 的任务下一轮再派
    5. 先收结果：dispatched 任务 → get_session 查 outcome → record_worker_done
       （按 dispatch_id 幂等，恰好一次）；failed 且配置允许时按熔断次数回 ready
    6. 枚举候选节点 running 会话 → free_slots（并发位取「节点运行会话」与
       「账本活跃派发」较大值；节点连接失败仍记账本侧，避免把它当成全空节点）
    7. 循环 pick_node：全满跳过；否则 create_session + send_prompt（含 worker
       契约前言）→ new_dispatch 登记派发记录 → transition(dispatched, …)；
       节点连接失败则本轮拉黑该节点
    8. save_tasks（--dry-run 跳过；--push-file 写回对应文件）
    9. 按 push_sync 模式 git commit（--push-file 只 add 该文件）
    10. 打印摘要
    """
    task_dir = args.task_dir or cfg.task_dir or tq.DEFAULT_TASK_DIR
    now_m = now_ms()

    # ---- 2. git pull（失败仅告警，不中断派发）----
    repo = tq.find_repo_root(task_dir)
    if args.push_sync in ("pull", "both") and not args.dry_run:
        try:
            tq.git_pull(repo)
        except Exception as e:
            print("[warn] git pull 失败: %s" % e)
    elif args.push_sync in ("pull", "both") and args.dry_run:
        print("[dry-run] 跳过 git pull")

    # ---- 3. 加载任务账本 ----
    if args.push_file:
        ledger = args.push_file
    else:
        ledger = tq.ledger_path(task_dir)
    tasks = tq.load_tasks(ledger)

    # ---- 3.5 需求 intake：从 git 提交读新需求 → 为本角色建 intake 任务 ----
    # 需求源 = git 提交（提交信息匹配 requirement_source.commit_pattern；需求内容
    # = 该提交变更的文件）。已处理需求有 <dir>/processed/<short>-<role>.json 标记。
    # intake 任务走常规状态机（pending→dispatched→done），产物在收结果时导入派生任务。
    intake_created = 0
    if (cfg.requirement_source or {}).get("enabled") and args.role and not args.push_file:
        intake_created = _intake_create(cfg, args, repo, tasks)
        if intake_created:
            print("[intake] 本轮从 git 读到 %d 个新需求，已建 intake 任务" % intake_created)

    # ---- 4. pending 任务（按 --role 过滤）----
    # 收结果之前先取 pending：本轮失败回 ready 的任务不在本列表，下一轮再派
    # （借 Orca「回 ready，由协调者决定」，避免失败任务同轮立刻抢槽位重试）。
    pending = tq.pending_for(tasks, args.role)
    if cfg.patrol.get("push_dependency_gating", False):
        ready = {t["task_id"] for t in tq.ready_tasks(tasks)}
        pending = [t for t in pending if t["task_id"] in ready]

    # ---- 5. 先收结果：dispatched 任务查 session 结局 ----
    # 收结果用 record_worker_done（按 dispatch_id 幂等，恰好一次）：stale 重试或
    # 另一位 master 先落定，都不会重复计数或覆盖已有终局报告。
    collected = 0
    requeued = 0
    intake_marker_paths = []   # 本轮新写的已处理标记（提交步骤一并 git commit）
    push_max_attempts = int(cfg.patrol.get("push_max_attempts") or 3)
    push_requeue_on_failed = bool(cfg.patrol.get("push_requeue_on_failed", True))
    for task in tq.dispatched_for(tasks):
        sid = task.get("dispatch_session")
        node_name = task.get("dispatch_node")
        if not sid or not node_name:
            continue
        spec = cfg.node_spec(node_name)
        if not spec:
            continue
        node = Node(spec, cfg)
        cc = node.cc()
        if not cc:
            node.close()
            continue
        try:
            sess = cc.get_session(sid)
            outcome = _outcome_of(sess)
            did = _current_dispatch_id(task)
            summary = "%s「%s」outcome=%s" % (
                node_name, (sess.get("title") or "")[:40], outcome or "?")
            if outcome in ("succeeded", "completed"):
                if task.get("kind") == "intake":
                    # 需求 intake 产物导入：成功 → 派生任务进账本（run_id 追溯需求）
                    # + 写已处理标记；产物缺失/无效 → 视「没能干完」回 ready 重试。
                    ok, entries, ierr = _intake_import(task, repo)
                    if ok:
                        ids = _intake_add_tasks(tasks, entries, task.get("owner_role"),
                                                "REQ-%s" % ((task.get("intake") or {}).get("short") or ""))
                        intake_marker_paths.append(_intake_write_marker(task, repo, cfg, now_m, ids))
                        if tq.record_worker_done(task, did, outcome,
                                                 summary=summary + "；intake 导入 %d 个任务" % len(ids),
                                                 now_ms=now_m):
                            collected += 1
                            print("  [intake] %s 完成：导入 %d 个任务，需求已标记处理"
                                  % (task.get("task_id"), len(ids)))
                    elif tq.record_worker_done(task, did, "failed",
                                               summary="intake 产物无效: %s" % ierr,
                                               now_ms=now_m):
                        collected += 1
                        print("  [intake] %s 产物无效: %s" % (task.get("task_id"), ierr))
                        if (push_requeue_on_failed
                                and int(task.get("attempts") or 0) < push_max_attempts):
                            tq.requeue(task, reason="intake 产物无效: %s" % ierr, now_ms=now_m)
                            requeued += 1
                elif tq.record_worker_done(task, did, outcome, summary=summary, now_ms=now_m):
                    # 干完了（结果不佳也写进 summary，不当失败）
                    collected += 1
                    if task.get("verify"):
                        vok, vdet, _vtext = _verify_task(task, cc, sid)
                        task["verification"] = {"ok": vok, "details": vdet, "at": now_m}
                        print("  [verify] %s %s" % (task.get("task_id"),
                              "通过" if vok else "失败: " + "; ".join(vdet)))
            elif outcome in ("failed", "error", "interrupted"):
                # 没能干完 → 失败；熔断未到且配置允许时回 ready（下一轮重派）
                if tq.record_worker_done(task, did, "failed", summary=summary, now_ms=now_m):
                    collected += 1
                    if (push_requeue_on_failed
                            and int(task.get("attempts") or 0) < push_max_attempts):
                        tq.requeue(task,
                                    reason="outcome=%s（第 %d/%d 次，回 ready）"
                                           % (outcome, int(task.get("attempts") or 0),
                                              push_max_attempts),
                                    now_ms=now_m)
                        requeued += 1
                        print("  [requeue] %s outcome=%s，回 ready（第 %d/%d 次）"
                              % (task.get("task_id"), outcome,
                                 int(task.get("attempts") or 0), push_max_attempts))
            # 其余（outcome 非终态）保持 dispatched
        except Exception as e:
            print("[warn] 收结果失败 %s: %s" % (sid, str(e)[:80]))
        finally:
            node.close()

    # ---- 5.5 前置 patrol：在分派新任务前，先恢复节点中断的会话 ----
    # 先检查已分派任务的完成情况（step 5 已收结果），再恢复节点所有中断的
    # 会话（interrupted / midwork / failed），释放并发位，避免新任务被派发
    # 到已满载的节点导致并发超过阈值。
    if not args.dry_run:
        push_opts = {
            "client": args.client,
            "since_hours": args.since_hours,
            "limit": args.limit,
            "dry_run": False,
            "explain": args.explain,
            "role": args.role,
            "workbuddy_only": args.workbuddy,
            "no_workbuddy": args.no_workbuddy,
            "force": args.force,
        }
        _patroller = Patroller(cfg, push_opts)
        _st = _patroller.run()
        print("── [pre-patrol] 巡检 %d | 原地恢复 %d | 换链恢复 %d | 降级 %d | 跳过 %d | 失败 %d ──"
              % (_st["sessions"], _st["resumed"], _st["switched"], _st["degraded"],
                 _st["skipped"], _st["failed"]))
    else:
        print("[dry-run] 跳过前置 patrol 恢复，仅执行分派演练")

    # ---- 6. 枚举候选节点 running 会话 ----
    # 候选节点按角色范围过滤：dev_lead 只派 dev_lead 的节点，test_lead 只派
    # test_lead 的节点。否则两条角色 cron（同一时刻触发）会同时看全量节点并
    # 各自按「空位最多」抢派——同一节点被两进程并发派发，超过其并发上限。
    role = cfg.role_spec(args.role) if args.role else {}
    allowed_nodes = None
    _sc = role.get("scope") or {}
    if _sc.get("nodes"):
        allowed_nodes = set(_sc["nodes"])
    candidate_nodes = []
    for spec in cfg.nodes:
        if not spec.get("enabled", True):
            continue
        if args.client and spec.get("name") != args.client:
            continue
        if allowed_nodes is not None and spec.get("name") not in allowed_nodes:
            continue
        candidate_nodes.append(spec)

    running_map = {}
    for spec in candidate_nodes:
        name = spec.get("name")
        if not name:
            continue
        # 账本侧活跃派发：本轮已派发、但可能尚未出现在节点枚举里的会话也占位，
        # 否则会超额派发（Orca：完成的 worker 不再占位；新派发立即计入）。
        live = tq.ledger_active_count(tasks, name)
        node = Node(spec, cfg)
        cc = node.cc()
        if not cc:
            node.close()
            running_map[name] = live
            continue
        try:
            sessions = node.list_sessions(limit=1000, since_ms=0)
            node_running = sum(1 for s in sessions if occupies_slot(s, now_m))
        except Exception:
            # 节点连接失败：按账本侧活跃派发计，别把它当「全空」去抢派发
            node_running = live
        node.close()
        running_map[name] = max(node_running, live)

    # ---- 7. 循环 pick_node 派发 ----
    dispatched_count = 0
    skipped = 0
    dead_nodes = set()  # 本轮连接失败/拉黑的节点（避免逐个任务白撞）

    for task in pending:
        alive_nodes = [s for s in candidate_nodes if s.get("name") not in dead_nodes]
        pick = tq.pick_node(alive_nodes, running_map)
        if pick is None:
            skipped += 1
            continue

        node_name, _slots = pick
        spec = cfg.node_spec(node_name)
        node = Node(spec, cfg)
        cc = node.cc()
        if not cc:
            node.close()
            skipped += 1
            continue

        if args.dry_run:
            print("[dry-run] 派发 %s → %s（%s）"
                  % (task.get("task_id"), node_name, (task.get("title") or "")[:40]))
            dispatched_count += 1
            running_map[node_name] = running_map.get(node_name, 0) + 1
            node.close()
            continue

        try:
            kwargs = {"model": task.get("model"), "title": task.get("title")}
            if task.get("agent"):
                kwargs["agent"] = task["agent"]
            if task.get("workdir"):
                kwargs["directory"] = task["workdir"]
            resp = cc.create_session(**kwargs)
            sid = resp.get("id") or (resp.get("data") or {}).get("id")
            if sid:
                # 先登记派发记录（拿到 dispatch_id 供契约前言用），再发指令
                rec = tq.new_dispatch(task, node_name, sid, now_ms=now_m)
                prompt = build_push_prompt(task, cfg, dispatch_rec=rec)
                cc.send_prompt(sid, prompt)
                tq.transition(task, "dispatched",
                             dispatch_node=node_name, dispatch_session=sid,
                             dispatched_at=now_m)
                dispatched_count += 1
                running_map[node_name] = running_map.get(node_name, 0) + 1
            else:
                skipped += 1
        except Exception as e:
            print("[warn] 派发失败 %s → %s: %s" % (task.get("task_id"), node_name, str(e)[:80]))
            if _is_conn_error(e):
                dead_nodes.add(node_name)
                print("  [dead] 节点 %s 连接失败，本轮拉黑该节点" % node_name)
            skipped += 1
        finally:
            node.close()

    # ---- 8. 写回账本（--dry-run 跳过）----
    if not args.dry_run:
        tq.save_tasks(ledger, tasks)

    # ---- 9. git commit ----
    if args.push_sync in ("commit", "both") and not args.dry_run:
        if args.push_file:
            tq.run_git(repo, ["add", args.push_file])
            tq.run_git(repo, ["commit", "-m", "同步任务账本"])
        else:
            # 账本按相对仓库根的路径提交（旧实现固定 add tasks.json，账本在 docs/tdd 时
            # 提交失败）；本轮 intake 已处理标记一并提交。账本可能是相对路径（--task-dir
            # 传相对路径），统一转绝对再求 repo 相对路径，避免 relpath 从 CWD 错算。
            _ledger_abs = os.path.abspath(ledger)
            _repo_abs = os.path.abspath(repo) if repo else os.getcwd()
            _paths = [os.path.relpath(_ledger_abs, _repo_abs).replace(os.sep, "/")]
            if intake_marker_paths:
                _paths += intake_marker_paths
            tq.git_commit(repo, "同步任务账本", paths=_paths)

    # ---- 10. 摘要 ----
    print("派发 %d | 收结果 %d | 跳过 %d | 回 ready %d | 账本 %s"
          % (dispatched_count, collected, skipped, requeued, os.path.basename(ledger)))
    return 0


# ============================================================ 入口
def build_parser():
    """构建 argparse 解析器（纯解析，不含业务逻辑）。"""
    ap = argparse.ArgumentParser(
        prog="patrol.py",
        description="opencode 会话巡检与中断恢复（本地 + 远程；429 按供应商规则恢复）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--inspect", action="store_true", help="只读巡检（分类统计，不写盘）")
    g.add_argument("--resume", action="store_true", help="恢复中断/失败/半途停下的会话")
    g.add_argument("--patrol", action="store_true", help="一轮完整巡检：分类→冷却→恢复")
    g.add_argument("--check-config", action="store_true", help="配置自检")
    g.add_argument("--cooldowns", action="store_true", help="查看模型冷却账本")
    g.add_argument("--reset-journal", action="store_true", help="清空恢复日志（解除防重复守卫）")
    g.add_argument("--init", action="store_true", help="首次初始化：生成本机配置（共用或项目级）")
    g.add_argument("--print-automation", action="store_true", help="生成 automation 任务规格（每角色一条 cron）")
    g.add_argument("--roles", action="store_true", help="查看角色（研发负责人 / 测试负责人）与范围")
    g.add_argument("--push", action="store_true", help="进入派发模式（主节点→工作节点任务分发）")
    ap.add_argument("--config", default="", help="配置文件路径（默认 ~/.config/opencode-tdd/config.json）")
    ap.add_argument("--project", default="", help="项目目录（项目级安装/叠加项目配置）")
    ap.add_argument("--install-mode", choices=["shared", "project"], default="shared",
                    help="安装模式：shared=共用（全局）/ project=项目自己用")
    ap.add_argument("--role", default="", help="以指定角色范围巡检（dev_lead / test_lead）")
    ap.add_argument("--schedule", default="", help="automation cron 表达式（默认每 2 小时）")
    ap.add_argument("--automation-mode", choices=["patrol", "push", "both"], default="both",
                    help="automation 任务模式（默认 both：先恢复再派发）")
    ap.add_argument("--push-task-dir", default="",
                    help="automation --push 的账本目录（默认 cfg.automation.push_task_dir）")
    ap.add_argument("--workbuddy", action="store_true", help="只处理 workbuddy 任务关联的会话")
    ap.add_argument("--no-workbuddy", action="store_true", help="禁用 workbuddy 任务发现")
    ap.add_argument("--client", default="", help="只处理指定节点名")
    ap.add_argument("--since-hours", type=float, default=None, help="只处理最近 N 小时内有活动的会话")
    ap.add_argument("--limit", type=int, default=0, help="每节点最多枚举/处理会话数")
    ap.add_argument("--dry-run", action="store_true", help="只读演练（不实际恢复）")
    ap.add_argument("--explain", action="store_true", help="打印详细跳过/判定原因")
    ap.add_argument("--json", action="store_true", help="--inspect 以 JSON 输出")
    ap.add_argument("--no-switch-model", action="store_true", help="429 只用当前模型原地恢复，不换链")
    ap.add_argument("--switch-only", action="store_true", help="429 只换回退链模型，不在当前模型重试")
    ap.add_argument("--force", action="store_true", help="忽略恢复日志（允许对已派生会话再次处置）")
    ap.add_argument("--clear-cooldowns", action="store_true", help="清空冷却账本（配合 --cooldowns）")
    # ---- --push 任务分发 ----
    ap.add_argument("--push-file", default="", help="只派发单任务文件（可选；缺省用账本 tasks.json）")
    ap.add_argument("--decompose", default="", help="从 JSON 规格导入任务（LLM 拆解产物）")
    ap.add_argument("--self-improve", action="store_true",
                    help="基于运行日志生成自我完善报告（只读，不改配置）")
    ap.add_argument("--report-file", default="",
                    help="把自我完善报告写到文件（默认只打印）")
    ap.add_argument("--push-sync", choices=["none", "pull", "commit", "both"], default="both",
                    help="git 同步模式：none/pull/commit/both（默认 both：先 pull 再 commit）")
    ap.add_argument("--task-dir", default="", help="任务账本目录（默认 docs/tdd）")
    ap.add_argument("--self-upgrade", action="store_true",
                    help="手动检查技能仓库是否有新版本并自动 --ff-only 升级（不受间隔节流）")
    ap.add_argument("--no-self-upgrade-check", action="store_true",
                    help="本次调用跳过「调用即检查新版本」")
    return ap


# ---------- 自升级：调用技能时检查新版本并自动升级 ----------

def _self_upgrade_repo_root(start_dir):
    """从 start_dir 向上找含 .git 的仓库根；找不到返回 ""。"""
    d = os.path.abspath(start_dir or "")
    for _ in range(8):
        gitish = os.path.join(d, ".git")
        if os.path.isdir(gitish) or os.path.isfile(gitish):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return ""
        d = parent
    return ""


def _self_upgrade_state_path(repo_root):
    """节流状态放 .git 内，不弄脏工作树。"""
    gitdir = os.path.join(repo_root, ".git")
    if os.path.exists(gitdir):
        return os.path.join(gitdir, "opencode-tdd-self-upgrade.json")
    return os.path.join(_HERE, "opencode-tdd-self-upgrade.json")


def _self_upgrade_short_err(err):
    s = " ".join(str(err or "").split())
    return s[:120] or "未知错误"


def _self_upgrade_record_state(path, now, behind):
    """best-effort 写节流状态（写失败不影响流程）。"""
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"last_check": now, "behind": behind}, f)
    except Exception:
        pass


def _self_upgrade_cfg(cfg):
    raw = cfg.raw if isinstance(cfg.raw, dict) else {}
    su = raw.get("self_upgrade")
    return su if isinstance(su, dict) else {}


def _self_upgrade_check(cfg, repo_root, git="git", timeout=15, ignore_interval=False):
    """检查技能仓库是否有新版本；干净则自动 --ff-only 升级。

    返回状态消息（"" = 静默：已是最新或间隔未到）。任何失败只打印警告，
    绝不影响主流程（不改配置、不抛异常）。
    """
    su = _self_upgrade_cfg(cfg)
    remote = str(su.get("remote") or "origin/main")
    if "/" not in remote:
        return "[self-upgrade] remote 配置无效（需 <remote>/<branch>）：%s" % remote
    rem, _, branch = remote.partition("/")
    timeout = max(1, min(int(su.get("fetch_timeout") or 15), 30))
    interval = max(0, int(su.get("interval_secs", 3600) or 0))
    state_path = _self_upgrade_state_path(repo_root)
    now = time.time()
    last = 0.0
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            last = float((json.load(f) or {}).get("last_check") or 0)
    except Exception:
        last = 0.0
    if not ignore_interval and interval and now - last < interval:
        return ""
    # 1) 脏树保护：有未提交改动就不拉（不覆盖本地工作）
    rc, out, _err = tq.run_git(repo_root, ["status", "--porcelain"],
                               git=git, timeout=timeout)
    if rc != 0:
        return "[self-upgrade] git status 失败，本轮跳过检查"
    if (out or "").strip():
        return "[self-upgrade] 本地有未提交改动，跳过自动升级（先提交或 stash）"
    # 2) fetch（只更新远端跟踪分支，不动工作树）
    rc, _o, err = tq.run_git(repo_root, ["fetch", rem], git=git, timeout=timeout)
    if rc != 0:
        return "[self-upgrade] 检查失败：%s" % _self_upgrade_short_err(err)
    # 3) 是否落后远端
    rc, out, err = tq.run_git(repo_root, ["rev-list", "--count", "HEAD..%s" % remote],
                              git=git, timeout=timeout)
    if rc != 0:
        return "[self-upgrade] 检查失败：%s" % _self_upgrade_short_err(err)
    behind = 0
    try:
        behind = int((out or "").splitlines()[0])
    except Exception:
        behind = 0
    _self_upgrade_record_state(state_path, now, behind)
    if behind <= 0:
        return ""
    if not su.get("auto_apply", True):
        return "[self-upgrade] 落后 %d 个提交（%s），auto_apply=false 未自动升级" \
               % (behind, remote)
    rc, _o, err = tq.run_git(repo_root, ["pull", "--ff-only", rem, branch],
                             git=git, timeout=timeout)
    if rc != 0:
        return "[self-upgrade] 落后 %d 个提交但 --ff-only 失败：%s" \
               % (behind, _self_upgrade_short_err(err))
    return "[self-upgrade] ✅ 已升级到 %s（+%d 提交）" % (remote, behind)


def cmd_self_upgrade(cfg, args, git="git"):
    """手动检查/升级（不受 interval 节流）。"""
    repo_root = _self_upgrade_repo_root(os.path.dirname(_HERE))
    if not repo_root:
        print("❌ 技能目录不是 git 仓库（无法升级）")
        return 1
    print("技能仓库: %s" % repo_root)
    msg = _self_upgrade_check(cfg, repo_root, git=git, ignore_interval=True)
    print(msg or "[self-upgrade] 已是最新（%s）"
          % (_self_upgrade_cfg(cfg).get("remote") or "origin/main"))
    return 0


def _self_upgrade_on_invoke(cfg, args, git="git"):
    """调用技能时自动检查新版本（间隔节流；--no-self-upgrade-check 关闭）。"""
    if os.environ.get("OPENCODE_TDD_SKIP_SELF_UPGRADE"):
        return
    if getattr(args, "no_self_upgrade_check", False) or getattr(args, "dry_run", False):
        return
    su = _self_upgrade_cfg(cfg)
    if not su.get("check_on_run", True):
        return
    repo_root = _self_upgrade_repo_root(os.path.dirname(_HERE))
    if not repo_root:
        return
    msg = _self_upgrade_check(cfg, repo_root, git=git)
    if msg:
        print(msg)


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)

    opts = {
        "client": args.client, "since_hours": args.since_hours,
        "limit": args.limit, "dry_run": args.dry_run, "explain": args.explain,
        "json": args.json, "no_switch_model": args.no_switch_model,
        "switch_only": args.switch_only, "force": args.force,
        "clear": args.clear_cooldowns,
        "project": args.project, "install_mode": args.install_mode,
        "role": args.role, "schedule": args.schedule,
        "automation_mode": args.automation_mode, "push_task_dir": args.push_task_dir,
        "workbuddy_only": args.workbuddy, "no_workbuddy": args.no_workbuddy,
    }

    # --init 不需要已存在的配置
    if args.init:
        return cmd_init(opts)

    cfg = load_config(args.config, project_dir=(args.project or None))

    if args.self_upgrade:
        return cmd_self_upgrade(cfg, args)
    # 调用即检查：间隔节流地检查技能仓库新版本，干净则自动 --ff-only 升级
    _self_upgrade_on_invoke(cfg, args)

    if args.self_improve:
        return cmd_self_improve(cfg, args)

    if args.decompose:
        return cmd_decompose(cfg, args)

    if args.push:
        return cmd_push(cfg, args)

    if args.check_config:
        return check_config(cfg, opts)
    if args.roles:
        return cmd_roles(cfg, opts)
    if args.print_automation:
        return cmd_print_automation(cfg, opts)
    if args.cooldowns:
        return cmd_cooldowns(cfg, opts)
    if args.reset_journal:
        save_journal(cfg.journal_file, {"sessions": {}, "inplace": {}, "children": {}})
        print("已清空恢复日志: %s" % cfg.journal_file)
        return 0
    if args.inspect:
        return inspect_sessions(cfg, opts)

    # --resume / --patrol
    if args.resume or args.patrol:
        p = Patroller(cfg, opts)
        if args.dry_run:
            print("═══ 恢复演练（dry-run，只读）═══")
        st = p.run()
        print("── 结果%s: 巡检 %d | 原地恢复 %d | 换链恢复 %d | 降级 %d | 跳过 %d | 失败 %d ──"
              % (("[%s]" % args.role) if args.role else "",
                 st["sessions"], st["resumed"], st["switched"], st["degraded"], st["skipped"], st["failed"]))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
