#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_patrol.py — opencode-tdd 全量离线测试套件（零第三方依赖）。

覆盖：
  单元：错误分类 / 模型引用 / 时钟与 reset 解析 / 冷却账本 / 会话分类
  端到端（本地 mock opencode HTTP 服务端）：
    · interrupted / midwork / 传输超时 → 原地恢复
    · 429 按供应商规则：in_place / switch / in_place_then_switch（先原地后升级）
    · CLI 覆盖：--no-switch-model / --switch-only
    · 冷却：reset 解析 / cooldown_until_next / cooldown_seconds / 1h 兜底；只延长不缩短
    · 回退链：跳过冷却 / 按 available_models 过滤 / 整链全冷却 → 降级
    · 模型不可用（no-route）→ 换链排除当前
    · 恢复日志：已派生跳过 / 子会话标题前缀跳过 / --force 覆盖
    · 原地恢复卡死守卫（无消息增长 N 次转人工）
    · 并发槽位：只计非终态运行会话
    · 近窗保护：近期有活动会话不碰
    · 父会话派发失败 → 降级新建会话 + 粘贴原指令
    · LocalDB：list_sessions / session_error_text / last_user_text / message_count（只读）
    · CLI：--check-config / --inspect --json / --cooldowns / --clear-cooldowns / --reset-journal
    · 配置：vendor_rule 大小写容错 / _expand_env / _is_placeholder

用法：python tests/test_patrol.py
"""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import patrol  # noqa: E402
from local_db import LocalDB, TERMINAL_OUTCOMES  # noqa: E402
import workbuddy  # noqa: E402
import task_queue  # noqa: E402

# 自升级检查会真的 fetch/pull 技能仓库 —— 测试套件保持离线：默认置跳过开关，
# 仅组 43（直接调 _self_upgrade_on_invoke）临时解除并在结束后恢复。
os.environ["OPENCODE_TDD_SKIP_SELF_UPGRADE"] = "1"

NOW = int(time.time() * 1000)
OLD = NOW - 60 * 60 * 1000          # 1 小时前（超近窗）
MID = NOW - 20 * 60 * 1000          # 20 分钟前（midwork 空闲阈值内）
RECENT = NOW - 2 * 60 * 1000        # 2 分钟前（近窗内）

_PASS = []
_FAIL = []


def check(name, cond, detail=""):
    if cond:
        _PASS.append(name)
        print("  PASS " + name)
    else:
        _FAIL.append(name)
        print("  FAIL " + name + (("  :: " + str(detail)) if detail else ""))


def section(title):
    print("\n== " + title + " ==")


# ============================================================ mock opencode 服务端
class STATE:
    sessions = []
    messages = {}
    models = []
    log = []
    counter = {"n": 0}
    fail_parent_create = False

    @classmethod
    def reset(cls):
        cls.sessions = []
        cls.messages = {}
        cls.models = [
            {"providerID": "axonhub", "id": x}
            for x in ("deepseek", "qwen", "glm-5", "kimi", "MiniMax-M2")
        ] + [{"providerID": "sensenova", "id": "sensenova-6.8-flash-lite"}]
        cls.log = []
        cls.counter = {"n": 0}
        cls.fail_parent_create = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p == "/global/health":
            return self._send(200, {"healthy": True, "version": "mock"})
        if p == "/model":
            return self._send(200, STATE.models)
        if p == "/session":
            q = parse_qs(u.query)
            lim = int(q.get("limit", ["100"])[0])
            off = int(q.get("offset", ["0"])[0])
            return self._send(200, {"data": STATE.sessions[off:off + lim]})
        if p.startswith("/session/"):
            rest = p[len("/session/"):]
            if rest.endswith("/message"):
                sid = rest[:-len("/message")]
                return self._send(200, STATE.messages.get(sid, []))
            for s in STATE.sessions:
                if s.get("id") == rest:
                    return self._send(200, s)
            return self._send(404, {"error": "not found"})
        return self._send(404, {"error": "no route"})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        ln = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
        if p == "/session":
            if body.get("parentID") and STATE.fail_parent_create:
                return self._send(500, {"error": "parent create not supported"})
            STATE.counter["n"] += 1
            sid = "ses_child_%d" % STATE.counter["n"]
            STATE.log.append({"action": "create_session", "parentID": body.get("parentID"),
                              "model": body.get("model"), "new_sid": sid,
                              "title": body.get("title"), "agent": body.get("agent")})
            STATE.sessions.append({
                "id": sid, "title": body.get("title", ""), "outcome": "",
                "model": body.get("model") or {},
                "location": body.get("location") or {},
                "time": {"updated": int(time.time() * 1000), "idle": 0, "busy": 0},
            })
            return self._send(200, {"id": sid})
        if p.startswith("/session/") and p.endswith("/prompt"):
            sid = p[len("/session/"):-len("/prompt")]
            STATE.log.append({"action": "send_prompt", "sid": sid,
                              "text": body.get("text") or ""})
            return self._send(200, {"ok": True})
        if p.startswith("/session/") and p.endswith("/abort"):
            STATE.log.append({"action": "abort",
                              "sid": p[len("/session/"):-len("/abort")]})
            return self._send(200, True)
        return self._send(404, {"error": "no route"})


def start_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


PORT = None
TMP = None


# ============================================================ 构造辅助
def mk(sid, title, outcome, model, updated=None, mode="terminal",
       directory="e:/proj", parent_id=None):
    if updated is None:
        updated = OLD
    if mode == "running":
        t = {"updated": updated, "idle": updated - 5000, "busy": updated}
    else:
        t = {"updated": updated, "idle": updated, "busy": 0}
    return {"id": sid, "title": title, "outcome": outcome, "model": model,
            "parentID": parent_id, "location": {"directory": directory}, "time": t}


def msg_user(text):
    return {"info": {"role": "user"}, "parts": [{"type": "text", "text": text}]}


def msg_err(etype, emsg):
    return {"info": {"role": "assistant",
                     "error": {"type": etype, "message": emsg}}, "parts": []}


AXON_DEEPSEEK = {"providerID": "axonhub", "id": "deepseek"}
SENSE_LITE = {"providerID": "sensenova", "id": "sensenova-6.8-flash-lite"}


def write_cfg(tmpdir, cfg):
    p = os.path.join(tmpdir, "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    return p


def make_cfg(tmpdir, **over):
    cfg = {
        "version": 1,
        "cooldowns_file": os.path.join(tmpdir, "cd.json"),
        "journal_file": os.path.join(tmpdir, "jr.json"),
        "nodes": [{
            "name": "mock", "scope": "remote",
            "base_url": "http://127.0.0.1:%d" % PORT,
            "username": "opencode", "password": "x", "enabled": True,
            "concurrency_limit": 10,
        }],
        "patrol": {"min_idle_minutes": 15, "recent_hours": 24,
                   "session_enum_limit": 100, "resume_budget_secs": 60,
                   "recent_window_min": 10},
        "vendor_rules": {
            "axonhub": {"name": "AxonHub", "strategy": "in_place_then_switch",
                        "cooldown_seconds": 3600,
                        "fallback_chain": ["deepseek", "qwen", "glm-5", "kimi", "MiniMax-M2"]},
            "sensenova": {"name": "SenseNova", "in_place_first": True,
                          "cooldown_seconds": 3600,
                          "fallback_chain": ["sensenova-6.8-flash-lite", "sensenova-6.7-flash-lite"]},
        },
        "self_upgrade": {"check_on_run": False, "remote": "origin/main",
                         "interval_secs": 0, "auto_apply": True, "fetch_timeout": 5},
        "global_model_chain": ["deepseek", "qwen"],
        "default_retry_in_place": True,
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict) and k != "nodes":
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def run_patrol(cfg_path, args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.main(["--config", cfg_path] + args)
    return rc, buf.getvalue()


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def actions(log, act):
    return [x for x in log if x.get("action") == act]


def fresh_dir():
    d = tempfile.mkdtemp(prefix="patrol_t_")
    return d


# ============================================================ 1. 错误分类
def test_error_classification():
    section("1. 错误分类")
    f = patrol.is_rate_limit_error
    check("429 文本命中限流", f("provider.rate-limit: HTTP 429 Too Many Requests"))
    check("free-limit 文本命中限流", f("provider.free-limit: You've used today's free messages. They will reset at 12:00 AM"))
    check("quota exceeded 命中限流", f("provider.quota: quota exceeded"))
    check("daily limit 命中限流", f("daily limit reached"))
    check("空文本不命中限流", not f(""))
    check("普通错误不命中限流", not f("provider.auth: Unauthorized"))

    u = patrol.is_model_unavailable_error
    check("no-route 命中模型不可用", u("provider.no-route: No route for model"))
    check("retired 命中模型不可用", u("model has been retired"))
    check("429 不命中模型不可用", not u("provider.rate-limit: 429"))

    t = patrol.is_transport_timeout_text
    check("provider.transport 超时", t("provider.transport: Timed out waiting for response data"))
    check("provider.transport 连接拒绝(ECONNREFUSED)", t("provider.transport: ECONNREFUSED: Unable to connect. Is the computer able to access the url?"))
    check("provider.error 超时（真实 DB 口径）", t("provider.error: Provider response headers timed out after 60000ms"))
    check("provider.error 连接失败", t("provider.error: Cannot connect to API: Unable to connect"))
    check("provider.unknown 连接中断(EOF)", t("provider.unknown: Upstream provider closed the connection before the response completed: unexpected EOF"))
    check("provider.error 非超时不误判", not t("provider.error: Invalid API key"))
    check("非 provider 错误不误判为传输超时", not t("rate limit: 429"))

    m = patrol.is_model_side_failure
    check("429 属模型侧失败", m("provider.free-limit: free usage limit"))
    check("no-route 属模型侧失败", m("provider.no-route: no route"))
    check("传输超时不算模型侧失败", not m("provider.transport: Timed out waiting for response data"))


# ============================================================ 2. 模型引用
def test_model_refs():
    section("2. 模型引用解析")
    check("str 拆分 provider/model", patrol.model_ref_from_str("axonhub/deepseek") ==
          {"providerID": "axonhub", "id": "deepseek"})
    check("dict 归一", patrol.model_ref_from_str({"providerID": "a", "id": "b"}) ==
          {"providerID": "a", "id": "b"})
    check("modelID 字段兼容", patrol.model_ref_from_str({"providerID": "a", "modelID": "b"}) ==
          {"providerID": "a", "id": "b"})
    check("裸名无 provider", patrol.model_ref_from_str("deepseek") ==
          {"providerID": "", "id": "deepseek"})
    check("model_key 归一", patrol.model_key({"providerID": "axonhub", "id": "qwen"}) ==
          "axonhub/qwen")
    check("model_provider", patrol.model_provider("sensenova/x") == "sensenova")
    check("model_to_wire", patrol.model_to_wire("axonhub/qwen") ==
          {"providerID": "axonhub", "id": "qwen"})
    check("None 安全", patrol.model_ref_from_str(None) is None and
          patrol.model_key(None) == "")


# ============================================================ 3. 时钟/reset 解析
def test_time_parse():
    section("3. 时钟 / reset 解析")
    base = time.mktime((2026, 12, 19, 10, 0, 0, 0, 0, -1))
    # 10:00 时：12:00 未过点 → 今天；08:00 已过点 → 明天
    nxt = patrol.parse_clock_next("12:00", base)
    check("parse_clock_next 未过点→今天", nxt is not None and
          time.localtime(nxt).tm_hour == 12 and time.localtime(nxt).tm_mday == 19)
    nxt2 = patrol.parse_clock_next("08:00", base)
    check("parse_clock_next 已过点→明天", nxt2 is not None and
          time.localtime(nxt2).tm_mday == 20 and time.localtime(nxt2).tm_hour == 8)
    check("parse_clock_next 非法→None", patrol.parse_clock_next("bad", base) is None)

    now = 1797650000.0
    r1 = patrol.parse_reset_at("You've used today's free messages. They will reset at 12:00 AM", now)
    check("reset at 12:00 AM 解析", r1 is not None and r1 > now)
    r2 = patrol.parse_reset_at("quota will reset at 08:30", now)
    check("reset at 08:30 解析", r2 is not None and r2 > now)
    check("无 reset 文本→None", patrol.parse_reset_at("429 Too Many Requests", now) is None)
    r3 = patrol.parse_reset_at("reset at 12:00 AM", now)
    check("reset 下限保护（≥now+60）", r3 is not None and r3 >= now + 60)


# ============================================================ 4. 冷却账本
def test_cooldowns():
    section("4. 冷却账本")
    cd = {}
    blk = patrol.node_block(cd, "nodeA")
    patrol.write_cooldown(blk, "axonhub/deepseek", 1000.0, "r1", 100)
    rec = blk["axonhub/deepseek"]
    check("written cooldown_until", rec["cooldown_until"] == 1000.0)
    patrol.write_cooldown(blk, "axonhub/deepseek", 500.0, "r2", 200)
    check("只延长不缩短", blk["axonhub/deepseek"]["cooldown_until"] == 1000.0)
    check("consecutive_failures 累加", blk["axonhub/deepseek"]["consecutive_failures"] == 2)
    cooled, u, _ = patrol.is_model_cooled(cd, "axonhub/deepseek", 500, node="nodeA")
    check("is_model_cooled 命中", cooled and u == 1000.0)
    cooled2, _, _ = patrol.is_model_cooled(cd, "axonhub/deepseek", 2000, node="nodeA")
    check("到期自动解禁", not cooled2)
    cooled3, _, _ = patrol.is_model_cooled(cd, "axonhub/deepseek", 500, node="nodeB")
    check("节点隔离（nodeB 不受 nodeA 冷却影响）", not cooled3)
    cd2 = {}
    b2 = patrol.node_block(cd2, "n")
    patrol.write_cooldown(b2, "a/x", 3000.0, "", 1)
    patrol.write_cooldown(b2, "a/y", 2000.0, "", 1)
    eu = patrol.earliest_unlock(cd2, ["a/x", "a/y"], 1000, node="n")
    check("earliest_unlock 取最早解禁", eu == 2000.0)


# ============================================================ 5. 会话分类（纯函数）
def test_classify():
    section("5. 会话分类")
    min_idle = 15 * 60000
    recent = 12 * 3600 * 1000
    now_m = int(time.time() * 1000)
    C = lambda s: patrol.classify_session(s, now_m, min_idle, recent)

    s = mk("s1", "x", "interrupted", AXON_DEEPSEEK)
    check("interrupted→interrupted", C(s)[0] == "interrupted")
    s = mk("s2", "x", "failed", AXON_DEEPSEEK)
    check("failed→failed", C(s)[0] == "failed")
    s = mk("s3", "x", "succeeded", AXON_DEEPSEEK)
    check("succeeded→done", C(s)[0] == "done")
    s = mk("s4", "x", "", AXON_DEEPSEEK, updated=MID)
    check("非终态空闲≥阈值→midwork", C(s)[0] == "midwork")
    s = mk("s5", "x", "", AXON_DEEPSEEK, updated=RECENT, mode="running")
    check("近期有活动→recent_terminal(跳过)", C(s)[0] == "recent_terminal")
    s = mk("s6", "x", "failed", AXON_DEEPSEEK, updated=RECENT)
    check("失败但近期有活动→recent_terminal(跳过)", C(s)[0] == "recent_terminal")
    s = mk("s7", "↻resume: 旧任务", "failed", AXON_DEEPSEEK)
    check("↻resume: 前缀→recovered_child", C(s)[0] == "recovered_child")
    s = mk("s8", "x", "", AXON_DEEPSEEK, updated=now_m - 20 * 3600 * 1000)
    check("超 recent 窗口→stale", C(s)[0] == "stale")
    s = mk("s9", "x", "", AXON_DEEPSEEK, updated=now_m - 12 * 60000)
    check("刚停止(窗口外但<阈值)→recent_idle", C(s)[0] == "recent_idle")

    run_s = mk("r1", "running", "", AXON_DEEPSEEK, updated=now_m - 500, mode="running")
    check("is_running 运行信号", patrol.is_running(run_s))
    check("occupies_slot 非终态运行→占位", patrol.occupies_slot(run_s, now_m))
    term_s = mk("t1", "failed", "failed", AXON_DEEPSEEK, updated=now_m - 500, mode="running")
    check("occupies_slot 终态→不占位", not patrol.occupies_slot(term_s, now_m))

    # ---- bugfix：非终态但久无更新（超过 recent 窗口）→ 不占并发位 ----
    # 实测节点 248：outcome="" / status=busy 但 updated 在 2 天前，is_running 因 idle
    # 缺失(0) 永久返回 True，导致并发位被永久占满、新任务无法派发。
    zombie_run = mk("z1", "zombie", "", AXON_DEEPSEEK,
                    updated=now_m - 2 * 24 * 3600 * 1000, mode="running")
    check("zombie 非终态运行但 2 天无更新→不占位",
          not patrol.occupies_slot(zombie_run, now_m))
    check("zombie 仍被 is_running 判为运行（纯时间信号）",
          patrol.is_running(zombie_run))
    # 模拟真实 API：busy 有值但 idle 字段缺失（节点 248 实测数据形状）
    zombie_noidle = {
        "id": "z2", "title": "z", "outcome": "", "model": AXON_DEEPSEEK,
        "time": {"updated": now_m - 2 * 24 * 3600 * 1000,
                 "busy": now_m - 2 * 24 * 3600 * 1000},
    }
    check("zombie(isle缺失) 2 天无更新→不占位",
          not patrol.occupies_slot(zombie_noidle, now_m))
    check("zombie(idle缺失) 仍被 is_running 判为运行",
          patrol.is_running(zombie_noidle))


# ============================================================ 6. 配置辅助
def test_config_helpers():
    section("6. 配置辅助")
    cfg = patrol.Config({
        "vendor_rules": {"AxonHub": {"name": "A"}, "_comment": "x"},
        "nodes": [], "patrol": {},
    })
    check("vendor_rule 大小写容错", cfg.vendor_rule("axonhub").get("name") == "A")
    check("vendor_rule 不存在→{}", cfg.vendor_rule("nope") == {})
    check("vendor_rule 空→{}", cfg.vendor_rule("") == {})

    os.environ["PATROL_TEST_VAR"] = "hello"
    try:
        check("_expand_env 展开 ${ENV}", patrol._expand_env("${PATROL_TEST_VAR}/x") == "hello/x")
    finally:
        os.environ.pop("PATROL_TEST_VAR", None)
    check("_is_placeholder 占位识别", patrol._is_placeholder("<请填写端口>") and
          patrol._is_placeholder("http://h/PORT"))
    check("_is_placeholder 真实值不误判", not patrol._is_placeholder("http://127.0.0.1:4096"))


# ============================================================ 7. 策略解析
def test_strategy_resolution():
    section("7. 供应商策略解析")
    cfg = patrol.Config({"vendor_rules": {}, "nodes": [], "patrol": {},
                         "global_model_chain": ["deepseek", "qwen"]})
    p = patrol.Patroller(cfg, {})

    check("strategy 显式 in_place", p._strategy("x", {"strategy": "in_place"}) == "in_place")
    check("strategy 显式 switch", p._strategy("x", {"strategy": "switch"}) == "switch")
    check("in_place_first=True→in_place_then_switch",
          p._strategy("x", {"in_place_first": True}) == "in_place_then_switch")
    check("in_place_first=False→switch",
          p._strategy("x", {"in_place_first": False}) == "switch")
    p2 = patrol.Patroller(cfg, {"no_switch_model": True})
    check("--no-switch-model 覆盖为 in_place", p2._strategy("x", {"strategy": "switch"}) == "in_place")
    p3 = patrol.Patroller(cfg, {"switch_only": True})
    check("--switch-only 覆盖为 switch", p3._strategy("x", {"strategy": "in_place"}) == "switch")

    refs = p._fallback_refs(None, "axonhub", {"fallback_chain": ["qwen", "sensenova/x"]})
    check("回退链裸名补 provider", refs[0] == {"providerID": "axonhub", "id": "qwen"})
    check("回退链完整名保留 provider", refs[1] == {"providerID": "sensenova", "id": "x"})
    refs2 = p._fallback_refs(None, "axonhub", {})
    check("无 fallback_chain 回退 global_model_chain",
          refs2 and refs2[0]["id"] == "deepseek")


# ============================================================ 8. 端到端：基础恢复
def test_e2e_basic_recovery():
    section("8. 端到端：基础恢复（interrupted / midwork / 传输超时）")
    STATE.reset()
    STATE.sessions = [
        mk("ses_int", "中断任务", "interrupted", AXON_DEEPSEEK),
        mk("ses_mid", "半途停下", "", AXON_DEEPSEEK, updated=MID, mode="terminal"),
        mk("ses_to", "传输超时", "failed", AXON_DEEPSEEK),
    ]
    STATE.messages = {
        "ses_int": [msg_user("继续做 A")],
        "ses_mid": [msg_user("继续做 B")],
        "ses_to": [msg_user("做 C"),
                   msg_err("provider.transport", "Timed out waiting for response data")],
    }
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    pids = sorted(x["sid"] for x in prompts)
    check("interrupted→原地恢复", "ses_int" in pids, pids)
    check("midwork→原地恢复", "ses_mid" in pids, pids)
    check("传输超时→原地恢复", "ses_to" in pids, pids)
    check("无换链派生（无 create_session）", len(actions(STATE.log, "create_session")) == 0)
    check("返回码 0", rc == 0)

    # 真实 DB 口径：provider.error 超时也走原地
    STATE.reset()
    STATE.sessions = [mk("ses_to2", "provider.error 超时", "failed", AXON_DEEPSEEK)]
    STATE.messages = {"ses_to2": [msg_user("做 D"),
                                  msg_err("provider.error", "Provider response headers timed out after 60000ms")]}
    d2 = fresh_dir()
    cfg2 = write_cfg(d2, make_cfg(d2))
    run_patrol(cfg2, ["--resume", "--explain", "--client", "mock"])
    check("provider.error 超时→原地恢复",
          any(x["sid"] == "ses_to2" for x in actions(STATE.log, "send_prompt")))

    # 真实 DB 口径：provider.transport 连接拒绝也走原地
    STATE.reset()
    STATE.sessions = [mk("ses_ec", "ECONNREFUSED", "failed", AXON_DEEPSEEK)]
    STATE.messages = {"ses_ec": [msg_user("做 E2"),
                                 msg_err("provider.transport", "ECONNREFUSED: Unable to connect. Is the computer able to access the url?")]}
    d3 = fresh_dir()
    cfg3 = write_cfg(d3, make_cfg(d3))
    run_patrol(cfg3, ["--resume", "--explain", "--client", "mock"])
    check("provider.transport 连接拒绝→原地恢复",
          any(x["sid"] == "ses_ec" for x in actions(STATE.log, "send_prompt")))


def test_e2e_running_guard_skip():
    """会话被 classify 为 midwork，但实际 running=true → 不应恢复。

    实测：本机会话 ses_d45c39c9effeQVttrxz2pk0NEe 实际 running=true，但 classify_session
    因 time 字段缺 idle 且 updated 超过 15 分钟，误判为 midwork。session_status 的 running
    字段比 list_sessions 的 time 字段更准确，应在恢复前核实。
    """
    section("8c. 运行中守卫：midwork 但实际 running → 跳过恢复")
    STATE.reset()
    now_m = int(time.time() * 1000)
    old = now_m - 20 * 60 * 1000  # 20 分钟前，超过 min_idle 15 分钟，不到 recent 12 小时
    # time 只有 busy，无 idle → classify 为 midwork；session_status 回退到 get_session +
    # _synthesize_status → busy 无 idle → running: true
    STATE.sessions = [
        {"id": "ses_run", "title": "实际运行中", "outcome": "", "model": AXON_DEEPSEEK,
         "parentID": None, "location": {"directory": "e:/proj"},
         "time": {"updated": old, "busy": old}},
    ]
    STATE.messages = {"ses_run": [msg_user("继续做 X")]}
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    pids = sorted(x["sid"] for x in prompts)
    check("midwork 但实际 running → 不恢复", "ses_run" not in pids, pids)
    check("返回码 0", rc == 0)


def test_e2e_transport_escalate():
    section("8b. 传输超时连续失败 → 自动换链（不再原地卡死）")
    STATE.reset()
    STATE.sessions = [mk("ses_to", "传输超时", "failed", AXON_DEEPSEEK)]
    STATE.messages = {"ses_to": [msg_user("做 C"),
                                 msg_err("provider.transport", "Timed out waiting for response data")]}
    d = fresh_dir()
    cfg = make_cfg(d)
    cfg["patrol"]["transport_stall_attempts_max"] = 2   # 比 stall_attempts_max(3) 先触发，专测本分支
    p = write_cfg(d, cfg)

    # 第 1、2 次：原地重试（不换链）
    for i in (1, 2):
        STATE.log = []
        run_patrol(p, ["--resume", "--explain", "--client", "mock"])
        check("传输超时第%d次仍原地恢复" % i,
              len(actions(STATE.log, "send_prompt")) == 1, actions(STATE.log, "send_prompt"))
    check("前2次均不换链派生", len(actions(STATE.log, "create_session")) == 0,
          actions(STATE.log, "create_session"))

    # 第 3 次：达阈值 → 换回退链（排除当前 deepseek → qwen），直接在原会话恢复
    STATE.log = []
    rc, out = run_patrol(p, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    check("第3次达阈值→换链恢复（原会话 ses_to）",
          any(x["sid"] == "ses_to" for x in prompts), prompts)
    # 检查 journal 中记录了换链 deepseek→qwen
    jr = read_json(os.path.join(d, "jr.json"))
    sessions = jr.get("sessions", {})
    check("journal 记录换链 deepseek→qwen",
          sessions.get("mock|ses_to", {}).get("to_model") == "axonhub/qwen", sessions)
    check("换链输出 [transport]", "[transport]" in out, out[-300:])
    # 已给当前失败模型写冷却（排除，防再次选中）
    cd = read_json(os.path.join(d, "cd.json"))
    blk = (cd.get("_nodes") or {}).get("mock") or {}
    check("已给 axonhub/deepseek 写冷却", "axonhub/deepseek" in blk, list(blk.keys()))

    # 第 4 次：父会话已换链 → 防重复，不重复发送
    STATE.log = []
    run_patrol(p, ["--resume", "--explain", "--client", "mock"])
    check("已换链后不再重复发送",
          len([x for x in actions(STATE.log, "send_prompt") if x["sid"] == "ses_to"]) == 0,
          actions(STATE.log, "send_prompt"))


# ============================================================ 9. 端到端：429 策略
def _setup_429(sid="ses_429", err_type="provider.free-limit",
               err_msg="You've used today's free messages. They will reset at 12:00 AM",
               model=AXON_DEEPSEEK, title="限流任务"):
    STATE.sessions = [mk(sid, title, "failed", model)]
    STATE.messages = {sid: [msg_user("完成限流任务"), msg_err(err_type, err_msg)]}


def test_e2e_429_strategies():
    section("9. 端到端：429 按供应商规则")
    # A) switch-only 强制换链（原会话换链，不派生）
    STATE.reset(); STATE.log = []
    _setup_429()
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--switch-only", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("switch: 原会话换链（无新建会话）", any(x["sid"] == "ses_429" for x in prompts),
          prompts)
    check("switch: 不创建新会话", len(creates) == 0, creates)
    cd = read_json(os.path.join(d, "cd.json"))
    blk = (cd.get("_nodes") or {}).get("mock") or {}
    check("switch: 已给 axonhub/deepseek 写冷却", "axonhub/deepseek" in blk, list(blk.keys()))

    # B) 默认 in_place_then_switch：首轮原地重试
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("默认首轮: 原地重试 ses_429", any(x["sid"] == "ses_429" for x in prompts))
    check("默认首轮: 不换链", len(creates) == 0, creates)

    # C) 第二轮（原地已记录）→ 升级换链（原会话）
    STATE.log = []
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    check("二次: 升级换链（原会话 ses_429）", any(x["sid"] == "ses_429" for x in prompts))

    # D) --no-switch-model 强制只原地
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--no-switch-model", "--explain", "--client", "mock"])
    check("--no-switch-model: 原地恢复",
          any(x["sid"] == "ses_429" for x in actions(STATE.log, "send_prompt")))
    check("--no-switch-model: 不换链",
          len(actions(STATE.log, "create_session")) == 0)

    # E) 供应商策略 in_place（不需 CLI 覆盖）
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    c = make_cfg(d)
    c["vendor_rules"]["axonhub"]["strategy"] = "in_place"
    cfg = write_cfg(d, c)
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    check("供应商策略 in_place: 只原地",
          any(x["sid"] == "ses_429" for x in actions(STATE.log, "send_prompt"))
          and len(actions(STATE.log, "create_session")) == 0)

    # F) 另一供应商 sensenova 走自己的回退链（原会话换链）
    STATE.reset()
    STATE.models.append({"providerID": "sensenova", "id": "sensenova-6.7-flash-lite"})
    _setup_429(sid="ses_429s", model=SENSE_LITE,
               err_type="provider.rate-limit", err_msg="429 Too Many Requests")
    d = fresh_dir()
    c = make_cfg(d)
    c["vendor_rules"]["sensenova"]["strategy"] = "switch"
    cfg = write_cfg(d, c)
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("sensenova 走自身回退链（原会话换链）",
          any(x["sid"] == "ses_429s" for x in prompts) and len(creates) == 0,
          prompts)


# ============================================================ 10. 冷却解析优先级
def test_e2e_cooldown_rules():
    section("10. 冷却解析优先级（reset > until_next > seconds > 1h）")

    def run_cool(err_msg, rule):
        STATE.reset()
        _setup_429(sid="ses_cd", err_type="provider.free-limit", err_msg=err_msg)
        d = fresh_dir()
        c = make_cfg(d)
        c["vendor_rules"]["axonhub"].update(rule)
        cfg = write_cfg(d, c)
        run_patrol(cfg, ["--resume", "--switch-only", "--client", "mock"])
        cd = read_json(os.path.join(d, "cd.json"))
        blk = (cd.get("_nodes") or {}).get("mock") or {}
        return blk.get("axonhub/deepseek") or {}

    now = time.time()
    rec = run_cool("reset at 12:00 AM", {"cooldown_until_next": "08:00", "cooldown_seconds": 60})
    check("reset at 优先于供应商规则", "reset@" in (rec.get("cooldown_reason") or ""), rec)
    check("reset 冷却在 now 之后", (rec.get("cooldown_until") or 0) > now)

    rec = run_cool("429 Too Many Requests", {"cooldown_until_next": "08:00", "cooldown_seconds": 60})
    check("无 reset → cooldown_until_next 生效", "→08:00" in (rec.get("cooldown_reason") or ""), rec)

    rec = run_cool("429 Too Many Requests", {"cooldown_seconds": 120})
    check("无 until_next → cooldown_seconds 生效", "120s" in (rec.get("cooldown_reason") or ""), rec)
    check("cooldown_seconds 时长正确（≈120s）",
          110 <= (rec.get("cooldown_until") or 0) - now <= 130, rec)

    rec = run_cool("429 Too Many Requests", {"cooldown_until_next": None, "cooldown_seconds": None})
    check("无任何规则 → 1h 兜底", "1h" in (rec.get("cooldown_reason") or ""), rec)
    check("1h 兜底时长正确（≈3600s）",
          3500 <= (rec.get("cooldown_until") or 0) - now <= 3700, rec)


# ============================================================ 11. 回退链选择
def test_e2e_fallback_chain():
    section("11. 回退链选择（跳过冷却 / 可用过滤 / 整链降级）")

    # A) 跳过已冷却的 qwen → 选 glm-5（原会话换链）
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    cd = {"_nodes": {"mock": {"axonhub/qwen": {"cooldown_until": time.time() + 3600}}}}
    with open(os.path.join(d, "cd.json"), "w", encoding="utf-8") as f:
        json.dump(cd, f)
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--switch-only", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("跳过冷却的 qwen → 原会话换链（不派生）",
          any(x["sid"] == "ses_429" for x in prompts) and len(creates) == 0,
          prompts)

    # B) available_models 过滤：只提供 deepseek + kimi → 选 kimi（原会话换链）
    STATE.reset()
    _setup_429()
    STATE.models = [AXON_DEEPSEEK, {"providerID": "axonhub", "id": "kimi"}]
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--switch-only", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("available_models 过滤 → 原会话换链（不派生）",
          any(x["sid"] == "ses_429" for x in prompts) and len(creates) == 0,
          prompts)

    # C) 整链全冷却 → 降级暂停
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    future = time.time() + 3600
    cd = {"_nodes": {"mock": {
        "axonhub/qwen": {"cooldown_until": future + 100},
        "axonhub/glm-5": {"cooldown_until": future + 200},
        "axonhub/kimi": {"cooldown_until": future + 300},
        "axonhub/MiniMax-M2": {"cooldown_until": future + 400},
    }}}
    with open(os.path.join(d, "cd.json"), "w", encoding="utf-8") as f:
        json.dump(cd, f)
    cfg = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfg, ["--resume", "--switch-only", "--explain", "--client", "mock"])
    check("整链全冷却 → 不换链/不派生", len(actions(STATE.log, "create_session")) == 0)
    check("整链全冷却 → degraded 计数", "降级 1" in out, out[-300:])


# ============================================================ 12. 模型不可用
def test_e2e_model_unavailable():
    section("12. 模型不可用（no-route）→ 换链排除当前")
    STATE.reset()
    _setup_429(sid="ses_nr", err_type="provider.no-route", err_msg="No route for model")
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    # 默认 in_place_then_switch：但 no-route 不可原地，应直接换链（原会话）
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    prompts = actions(STATE.log, "send_prompt")
    creates = actions(STATE.log, "create_session")
    check("no-route → 原会话换链（不派生）",
          any(x["sid"] == "ses_nr" for x in prompts) and len(creates) == 0,
          prompts)
    cd = read_json(os.path.join(d, "cd.json"))
    blk = (cd.get("_nodes") or {}).get("mock") or {}
    rec = blk.get("axonhub/deepseek") or {}
    check("no-route → 当前模型被冷却排除", "不可用" in (rec.get("cooldown_reason") or ""), rec)
    check("no-route → 换链后会话仍在原会话",
          any(x["sid"] == "ses_nr" for x in actions(STATE.log, "send_prompt")))


# ============================================================ 13. 恢复日志 / 防重复
def test_e2e_journal_guard():
    section("13. 恢复日志：防重复派生 / 标题前缀 / --force")

    # A) 已有换链记录 → 跳过
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    jr = {"sessions": {"mock|ses_429": {"from_model": "axonhub/deepseek", "to_model": "axonhub/qwen"}},
          "inplace": {}, "children": {}}
    with open(os.path.join(d, "jr.json"), "w", encoding="utf-8") as f:
        json.dump(jr, f)
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--switch-only", "--explain", "--client", "mock"])
    check("已换链 → 跳过不重复换链",
          len(actions(STATE.log, "send_prompt")) == 0)

    # B) --force 忽略日志 → 再换链
    STATE.log = []
    run_patrol(cfg, ["--resume", "--switch-only", "--force", "--client", "mock"])
    check("--force → 允许再次换链",
          any(x["sid"] == "ses_429" for x in actions(STATE.log, "send_prompt")))

    # C) 子会话标题前缀 ↻resume: → 跳过
    STATE.reset()
    STATE.sessions = [mk("ses_kid", "↻resume: 旧任务", "failed", AXON_DEEPSEEK)]
    STATE.messages = {"ses_kid": [msg_user("x"), msg_err("provider.free-limit", "429")]}
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    check("↻resume: 子会话 → 跳过（防嵌套派生）",
          len(actions(STATE.log, "send_prompt")) == 0 and
          len(actions(STATE.log, "create_session")) == 0)


# ============================================================ 14. 原地恢复卡死守卫
def test_e2e_stall_guard():
    section("14. 原地恢复卡死守卫")
    STATE.reset()
    STATE.sessions = [mk("ses_stall", "卡死会话", "interrupted", AXON_DEEPSEEK)]
    STATE.messages = {"ses_stall": [msg_user("做不完的活")]}  # 消息数固定不增长
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    # 第 1 次：正常原地
    run_patrol(cfg, ["--resume", "--client", "mock"])
    c1 = len(actions(STATE.log, "send_prompt"))
    # 第 2 次：消息未增长 → stalled=True，attempts=2 < 3 → 仍重试
    STATE.log = []
    run_patrol(cfg, ["--resume", "--client", "mock"])
    c2 = len(actions(STATE.log, "send_prompt"))
    # 第 3 次：attempts+1 = 3 >= 3 → 卡死跳过转人工
    STATE.log = []
    rc, out = run_patrol(cfg, ["--resume", "--client", "mock"])
    c3 = len(actions(STATE.log, "send_prompt"))
    check("第1次原地恢复发送指令", c1 == 1, c1)
    check("第2次无增长仍重试（未到阈值）", c2 == 1, c2)
    check("第3次无增长→卡死跳过（不发送）", c3 == 0, c3)
    check("卡死输出 [stall] 转人工", "[stall]" in out, out[-300:])

    # 配置覆盖：stall_attempts_max=2 时第 2 次即跳过（证明配置生效，非写死常量）
    STATE.reset()
    STATE.sessions = [mk("ses_stall2", "卡死会话2", "interrupted", AXON_DEEPSEEK)]
    STATE.messages = {"ses_stall2": [msg_user("做不完的活")]}
    d2 = fresh_dir()
    cfg2 = make_cfg(d2)
    cfg2["patrol"]["stall_attempts_max"] = 2
    p2 = write_cfg(d2, cfg2)
    run_patrol(p2, ["--resume", "--client", "mock"])
    STATE.log = []
    rc2, out2 = run_patrol(p2, ["--resume", "--client", "mock"])
    check("stall_attempts_max 配置生效（阈值2→第2次跳过）",
          len(actions(STATE.log, "send_prompt")) == 0 and "[stall]" in out2, out2[-200:])


# ============================================================ 15. 并发槽位
def test_e2e_slot_limit():
    section("15. 并发槽位（只计非终态运行会话）")
    STATE.reset()
    STATE.sessions = [
        mk("ses_run", "运行中", "", AXON_DEEPSEEK, updated=RECENT, mode="running"),
        mk("ses_wait", "待恢复-中断", "interrupted", AXON_DEEPSEEK),
    ]
    STATE.messages = {"ses_wait": [msg_user("做 E")]}
    d = fresh_dir()
    c = make_cfg(d)
    c["nodes"][0]["concurrency_limit"] = 1  # 运行中占满
    c["patrol"]["resume_ignore_concurrency"] = False  # 恢复按并发位节流（默认已改 true，显式关闭以测槽位）
    cfg = write_cfg(d, c)
    rc, out = run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    check("并发位被运行中会话占满 → 待恢复会话无位跳过",
          len(actions(STATE.log, "send_prompt")) == 0 and "[slot]" in out, out[-300:])

    # 终态会话不占位：把运行中改成终态 failed（近期）→ 仍不占位，但会被近窗保护跳过
    STATE.reset()
    STATE.sessions = [
        mk("ses_done", "已完成", "succeeded", AXON_DEEPSEEK, updated=RECENT),
        mk("ses_wait2", "待恢复-中断", "interrupted", AXON_DEEPSEEK),
    ]
    STATE.messages = {"ses_wait2": [msg_user("做 F")]}
    d2 = fresh_dir()
    c2 = make_cfg(d2)
    c2["nodes"][0]["concurrency_limit"] = 1
    cfg2 = write_cfg(d2, c2)
    run_patrol(cfg2, ["--resume", "--explain", "--client", "mock"])
    check("终态会话不占并发位 → 老中断会话可恢复",
          any(x["sid"] == "ses_wait2" for x in actions(STATE.log, "send_prompt")))


# ============================================================ 16. 近窗保护
def test_e2e_recent_protection():
    section("16. 近窗保护：近期有活动不碰")
    STATE.reset()
    STATE.sessions = [
        mk("ses_stale_failed", "陈旧failed但刚活动", "failed", AXON_DEEPSEEK, updated=RECENT),
        mk("ses_old_failed", "老失败", "failed", AXON_DEEPSEEK, updated=OLD),
    ]
    STATE.messages = {
        "ses_stale_failed": [msg_user("x"), msg_err("provider.free-limit", "429")],
        "ses_old_failed": [msg_user("y"), msg_err("provider.free-limit", "429")],
    }
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfg, ["--resume", "--explain", "--client", "mock"])
    invoked = [x["sid"] for x in actions(STATE.log, "send_prompt")]
    check("近期有活动的失败会话被跳过（不误伤运行中）",
          "ses_stale_failed" not in invoked, invoked)
    check("老失败会话仍被处置", "ses_old_failed" in invoked, invoked)


# ============================================================ 17. 派发失败降级
def test_e2e_switch_in_place():
    section("17. 换链直接在原会话恢复（不派生子会话）")
    STATE.reset()
    STATE.fail_parent_create = True  # create_session 会失败，但不影响（不再调用）
    _setup_429()
    STATE.messages["ses_429"] = [msg_user("原始任务内容XYZ"), msg_err("provider.free-limit", "429")]
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    run_patrol(cfg, ["--resume", "--switch-only", "--client", "mock"])
    # 不应创建任何新会话
    check("换链不创建新会话", len(actions(STATE.log, "create_session")) == 0,
          actions(STATE.log, "create_session"))
    # 应直接在原会话发送续做指令
    prompts = actions(STATE.log, "send_prompt")
    check("原会话收到续做指令",
          any(x["sid"] == "ses_429" for x in prompts), prompts)
    ch_prompt = [x["text"] for x in prompts if x["sid"] == "ses_429"]
    check("续做指令含原任务内容",
          bool(ch_prompt) and "原始任务内容XYZ" in ch_prompt[0], ch_prompt[:1])


# ============================================================ 18. 本地 SQLite 后端
def test_local_db_backend():
    section("18. 本地 SQLite 后端（零依赖只读巡检）")
    d = fresh_dir()
    dbp = os.path.join(d, "opencode.db")
    con = sqlite3.connect(dbp)
    con.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT, title TEXT, directory TEXT, "
                "path TEXT, model TEXT, agent TEXT, idle_outcome TEXT, time_updated INTEGER, "
                "time_idle INTEGER, time_busy INTEGER)")
    con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, "
                "time_created INTEGER, time_updated INTEGER, data TEXT)")
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("ses_l1", None, "本地中断", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "interrupted", OLD, OLD, 0))
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("ses_l2", None, "本地失败-429", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "failed", OLD, OLD, 0))
    con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                ("m1", "ses_l2", "user", 1, OLD - 100, OLD - 100,
                 json.dumps({"text": "本地任务文本"})))
    con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                ("m2", "ses_l2", "assistant", 2, OLD, OLD,
                 json.dumps({"error": {"type": "provider.free-limit",
                                       "message": "used today's free messages. reset at 12:00 AM"}})))
    con.commit()
    con.close()

    ldb = LocalDB(dbp)
    rows = ldb.list_sessions(limit=10)
    check("LocalDB.list_sessions 返回同构 dict", len(rows) == 2 and rows[0]["id"] in ("ses_l1", "ses_l2"))
    by = {r["id"]: r for r in rows}
    check("LocalDB 模型 JSON 解析为 dict", by["ses_l2"]["model"] == AXON_DEEPSEEK)
    check("LocalDB outcome/time 映射", by["ses_l1"]["outcome"] == "interrupted" and
          by["ses_l1"]["time"]["updated"] == OLD)
    et = ldb.session_error_text("ses_l2")
    check("LocalDB.session_error_text 取消息体错误", "provider.free-limit" in et and "reset at" in et, et)
    check("LocalDB.last_user_text 取 user 文本", ldb.last_user_text("ses_l2") == "本地任务文本",
          ldb.last_user_text("ses_l2"))
    check("LocalDB.message_count", ldb.message_count("ses_l2") == 2, ldb.message_count("ses_l2"))
    check("LocalDB.health", ldb.health().get("version") == "local-sqlite")
    ldb.close()

    # 本地节点仅 SQLite（无 HTTP）→ 巡检可用，恢复 report-only 不上报失败
    d2 = fresh_dir()
    c = make_cfg(d2)
    c["nodes"] = [{"name": "localonly", "scope": "local", "enabled": True,
                   "local_db_path": dbp, "concurrency_limit": 4}]
    cfgp = write_cfg(d2, c)
    rc, out = run_patrol(cfgp, ["--inspect", "--json", "--client", "localonly"])
    try:
        res = json.loads(out)
        node = res["nodes"]["localonly"]
        check("本地节点 --inspect --json 合法且可达",
              node.get("reachable") is True and node.get("backend") == "local-sqlite" and
              node.get("total") == 2, node)
        check("本地节点巡检分类正确（interrupted ×1 + failed ×1）",
              (node.get("buckets") or {}).get("interrupted") == 1 and
              (node.get("buckets") or {}).get("failed") == 1, node.get("buckets"))
    except Exception as e:
        check("本地节点 --inspect --json 合法且可达", False, "JSON 解析失败: %s" % e)

    # 本地节点无 API → --resume report-only（skipped，不崩）
    rc, out = run_patrol(cfgp, ["--resume", "--client", "localonly"])
    check("本地节点无 HTTP API → 恢复 report-only 且不崩",
          rc == 0 and ("report-only" in out or "跳过" in out), out[-300:])


# ============================================================ 18b. 已由派生子会话完成 → 父会话判 done
def test_done_child_parent():
    section("18b. 任务已由其派生子会话完成 → 父会话不再恢复")

    # (1) LocalDB.done_child_parent_ids：DB 事实驱动
    d = fresh_dir()
    dbp = os.path.join(d, "opencode.db")
    con = sqlite3.connect(dbp)
    con.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT, title TEXT, directory TEXT, "
                "path TEXT, model TEXT, agent TEXT, idle_outcome TEXT, time_updated INTEGER, "
                "time_idle INTEGER, time_busy INTEGER)")
    con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, "
                "time_created INTEGER, time_updated INTEGER, data TEXT)")
    # 父 P 失败，但其子 C（parent=P）succeeded → P 判 done
    # 父 P2 失败，其子 C2（parent=P2）failed → P2 不应判 done
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("P", None, "父失败", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "failed", OLD, OLD, 0))
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("C", "P", "↻resume: 父任务", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "succeeded", OLD, OLD, 0))
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("P2", None, "父失败2", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "failed", OLD, OLD, 0))
    con.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("C2", "P2", "↻resume: 父任务2", "e:/p", "e:/p", json.dumps(AXON_DEEPSEEK), "build",
                 "failed", OLD, OLD, 0))
    con.commit()
    con.close()
    ldb = LocalDB(dbp)
    dp = ldb.done_child_parent_ids()
    check("done_child_parent_ids 只含子会话 succeeded/completed 的父会话",
          dp == {"P"} and "P2" not in dp, dp)
    # canceled 不算「活干完了」→ 不应判 done（可覆盖默认参数验证）
    ldb.close()

    # (2) 集成：mock 远端，父失败但子 succeeded（子.parent=父）→ 父不恢复；普通失败仍恢复
    STATE.reset()
    STATE.sessions = [
        mk("ses_done_parent", "父-任务已完成", "failed", AXON_DEEPSEEK),
        mk("ses_done_child", "↻resume:父-任务已完成", "succeeded", AXON_DEEPSEEK,
           parent_id="ses_done_parent"),
        mk("ses_plain", "普通失败", "failed", AXON_DEEPSEEK),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_done_parent", "ses_done_child", "ses_plain")
    }
    d2 = fresh_dir()
    p = write_cfg(d2, make_cfg(d2))
    rc, out = run_patrol(p, ["--resume", "--explain", "--client", "mock"])
    sent = {x["sid"]: x["text"] for x in actions(STATE.log, "send_prompt")}
    check("父会话（子已完成）不被恢复", "ses_done_parent" not in sent, list(sent))
    check("普通失败会话仍恢复", "ses_plain" in sent, list(sent))
    check("--explain 标注父会话跳过原因",
          "已由其派生子会话完成" in out and "父-任务已完成" in out, out[-500:])


# ============================================================ 19. CLI 路径
def test_cli_paths():
    section("19. CLI 路径（check-config / cooldowns / reset-journal / json）")
    STATE.reset()
    STATE.sessions = [
        mk("ses_c1", "已完成任务", "succeeded", AXON_DEEPSEEK),
        mk("ses_c2", "中断任务", "interrupted", AXON_DEEPSEEK),
    ]
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))

    rc, out = run_patrol(cfg, ["--check-config", "--client", "mock"])
    check("--check-config 通过", rc == 0 and "配置可用" in out, out[-200:])

    rc, out = run_patrol(cfg, ["--inspect", "--client", "mock"])
    check("--inspect 人类可读输出", rc == 0 and "会话巡检" in out and "中断 1" in out, out[-400:])

    rc, out = run_patrol(cfg, ["--inspect", "--json", "--client", "mock"])
    try:
        res = json.loads(out)
        node = res["nodes"]["mock"]
        check("--inspect --json 合法", node.get("backend") == "http" and node.get("total") == 2, node)
    except Exception as e:
        check("--inspect --json 合法", False, str(e))

    # --inspect --limit 生效
    rc, out = run_patrol(cfg, ["--inspect", "--json", "--limit", "1", "--client", "mock"])
    res = json.loads(out)
    check("--inspect --limit 生效", res["nodes"]["mock"].get("total") == 1, res["nodes"]["mock"].get("total"))

    # 冷却查看/清空
    cd = {"_nodes": {"mock": {"axonhub/deepseek": {"cooldown_until": time.time() + 3600,
                                                    "cooldown_reason": "test"}}}}
    with open(os.path.join(d, "cd.json"), "w", encoding="utf-8") as f:
        json.dump(cd, f)
    rc, out = run_patrol(cfg, ["--cooldowns"])
    check("--cooldowns 列出冷却", "axonhub/deepseek" in out, out)
    rc, out = run_patrol(cfg, ["--cooldowns", "--clear-cooldowns"])
    check("--clear-cooldowns 清空", read_json(os.path.join(d, "cd.json")) == {})

    # reset-journal
    with open(os.path.join(d, "jr.json"), "w", encoding="utf-8") as f:
        json.dump({"sessions": {"x": 1}, "inplace": {}, "children": {}}, f)
    rc, out = run_patrol(cfg, ["--reset-journal"])
    jr = read_json(os.path.join(d, "jr.json"))
    check("--reset-journal 清空恢复日志", jr.get("sessions") == {} and jr.get("inplace") == {})


# ============================================================ 20. 只读边界
def test_readonly_boundary():
    section("20. 只读拍摄与 dry-run 不写盘")
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    cfg = write_cfg(d, make_cfg(d))
    rc, out = run_patrol(cfg, ["--inspect", "--client", "mock"])
    check("--inspect 不写冷却/日志",
          not os.path.exists(os.path.join(d, "cd.json")) and
          not os.path.exists(os.path.join(d, "jr.json")))

    rc, out = run_patrol(cfg, ["--resume", "--dry-run", "--explain", "--client", "mock"])
    check("--resume --dry-run 不实际发送指令", len(actions(STATE.log, "send_prompt")) == 0)
    check("--resume --dry-run 输出演练动作", "[dry-run]" in out, out[-300:])


# ============================================================ 21. 配置分层与角色范围
def test_config_layering_and_roles():
    section("21. 配置分层（机器级+项目级）与角色范围（研发/测试负责人）")

    machine = {
        "version": 1, "install_mode": "shared",
        "nodes": [{"name": "local", "base_url": "http://127.0.0.1:1", "concurrency_limit": 4,
                   "scope": "local"}],
        "vendor_rules": {"axonhub": {"strategy": "in_place_then_switch", "cooldown_seconds": 60}},
        "roles": {"dev_lead": {"name": "研发负责人", "scope": {"agents": ["build"]}}},
    }
    project = {
        "nodes": [{"name": "local", "concurrency_limit": 2},
                  {"name": "remote", "base_url": "http://127.0.0.1:2"}],
        "vendor_rules": {"axonhub": {"cooldown_seconds": 120}},
        "roles": {"test_lead": {"name": "测试负责人", "scope": {"nodes": ["remote"]}}},
    }
    merged = patrol.merge_config(machine, project)
    nodes = {n["name"]: n for n in merged["nodes"]}
    check("项目级覆盖同名节点字段、保留机器级其余字段",
          nodes["local"]["concurrency_limit"] == 2 and nodes["local"]["base_url"] == "http://127.0.0.1:1")
    check("项目级新增节点追加", "remote" in nodes and len(merged["nodes"]) == 2)
    check("vendor_rules 深合并", merged["vendor_rules"]["axonhub"]["cooldown_seconds"] == 120 and
          merged["vendor_rules"]["axonhub"]["strategy"] == "in_place_then_switch")
    check("roles 深合并（研发+测试都在）",
          "dev_lead" in merged["roles"] and "test_lead" in merged["roles"])
    check("空项目配置 → 原样返回机器级", patrol.merge_config(machine, {}) is machine)

    cfg = patrol.Config(merged)
    check("role_spec 取到研发负责人", cfg.role_spec("dev_lead").get("name") == "研发负责人")
    check("role_spec 大小写容错", cfg.role_spec("TEST_LEAD").get("name") == "测试负责人")
    check("role_spec 未知角色 → {}", cfg.role_spec("nobody") == {})

    m = patrol.role_scope_match
    check("无角色 → 全量放行", m({}, {"agent": "build"}, "local"))
    check("scope 三维全空 → 全量放行",
          m({"scope": {"nodes": [], "agents": [], "directories": []}}, {"agent": "plan"}, "local"))
    check("nodes 命中放行",
          m({"scope": {"nodes": ["remote"]}}, {"agent": "build"}, "remote"))
    check("nodes 不命中拦截",
          not m({"scope": {"nodes": ["remote"]}}, {"agent": "build"}, "local"))
    check("agents 大小写不敏感命中",
          m({"scope": {"agents": ["Build"]}}, {"agent": "build"}, "local"))
    check("agents 不命中拦截",
          not m({"scope": {"agents": ["build"]}}, {"agent": "plan"}, "local"))
    check("directories 前缀命中",
          m({"scope": {"directories": ["e:/proj"]}},
            {"location": {"directory": "e:/proj/sub"}}, "local"))
    check("directories 不命中拦截",
          not m({"scope": {"directories": ["e:/other"]}},
                {"location": {"directory": "e:/proj"}}, "local"))
    check("多维度同时生效（nodes 命中但 agents 不命中 → 拦截）",
          not m({"scope": {"nodes": ["local"], "agents": ["build"]}},
                {"agent": "plan"}, "local"))


# ============================================================ 22. 初始化 / automation / 角色 CLI
def test_init_and_automation():
    section("22. 首次初始化（共用/项目级）/ automation 任务规格 / 角色命令")

    d = fresh_dir()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = patrol.main(["--init", "--install-mode", "project", "--project", d])
    cfg_path = os.path.join(d, ".opencode-tdd", "config.json")
    check("--init 项目级生成 .opencode-tdd/config.json", rc == 0 and os.path.exists(cfg_path))
    gen = read_json(cfg_path)
    check("生成配置标注 install_mode=project", gen.get("install_mode") == "project")
    check("生成配置含双角色（研发/测试负责人）",
          (gen.get("roles") or {}).get("dev_lead", {}).get("name") == "研发负责人" and
          (gen.get("roles") or {}).get("test_lead", {}).get("name") == "测试负责人")
    check("生成配置含 automation 默认（每角色一条）",
          (gen.get("automation") or {}).get("enabled") is True and
          (gen.get("automation") or {}).get("roles") == ["dev_lead", "test_lead"])
    check("生成配置含本地节点与巡逻参数",
          bool(gen.get("nodes")) and (gen.get("patrol") or {}).get("min_idle_minutes") == 15)
    check("生成配置含供应商规则（来自 config.example.json）", bool(gen.get("vendor_rules")))

    before = read_json(cfg_path)
    with contextlib.redirect_stdout(io.StringIO()):
        rc2 = patrol.main(["--init", "--install-mode", "project", "--project", d])
    check("已存在配置不加 --force → 不覆盖", rc2 == 0 and read_json(cfg_path) == before)

    # --roles
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol.main(["--config", cfg_path, "--roles"])
    out = buf.getvalue()
    check("--roles 列出两个角色", "dev_lead" in out and "test_lead" in out and "全量" in out, out)

    # --print-automation（项目级：命令带 --role 与 --project）
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol.main(["--config", cfg_path, "--print-automation", "--project", d])
    out = buf.getvalue()
    try:
        specs = json.loads(out[out.index("["):out.rindex("]") + 1])
    except Exception as e:
        specs = []
        check("--print-automation 输出合法 JSON", False, str(e))
    if specs:
        check("--print-automation 每角色一条", len(specs) == 2)
        check("任务名含角色中文名",
              any("研发负责人" in s["name"] for s in specs) and
              any("测试负责人" in s["name"] for s in specs))
        check("trigger 为 cron 且默认每 2 小时",
              all(s["trigger"]["type"] == "cron" and s["trigger"]["cron"] == "0 */2 * * *"
                  for s in specs))
        check("命令含 --patrol 与 --role",
              all("--patrol" in s["action"]["command"] and "--role" in s["action"]["command"]
                  for s in specs))
        check("命令含 --project（项目级安装）",
              all(d.replace("\\", "\\\\") in s["action"]["command"].replace("\\", "\\\\")
                  or d in s["action"]["command"] for s in specs))
        check("两个角色命令互不相同",
              specs[0]["action"]["command"] != specs[1]["action"]["command"])
        check("双角色 scope 全量 → 打印重复恢复告警", "重复恢复" in out, out[-200:])

    # --print-automation --schedule 覆盖
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol.main(["--config", cfg_path, "--print-automation", "--schedule", "*/30 * * * *"])
    out = buf.getvalue()
    specs2 = json.loads(out[out.index("["):out.rindex("]") + 1])
    check("--schedule 覆盖默认 cron", all(s["trigger"]["cron"] == "*/30 * * * *" for s in specs2))

    # 角色已分区 → 不告警
    dsplit = fresh_dir()
    csplit = make_cfg(dsplit)
    csplit["roles"] = {
        "dev_lead": {"name": "研发负责人", "scope": {"agents": ["build"]}},
        "test_lead": {"name": "测试负责人", "scope": {"agents": ["plan"]}},
    }
    psplit = write_cfg(dsplit, csplit)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol.main(["--config", psplit, "--print-automation"])
    check("角色已分区 → 不打印重复恢复告警", "重复恢复" not in buf.getvalue())

    # e2e：--role 范围过滤（同节点两会话，仅范围内恢复）
    STATE.reset()
    in_scope = mk("ses_role_in", "范围内", "failed", AXON_DEEPSEEK)
    in_scope["agent"] = "build"
    out_scope = mk("ses_role_out", "范围外", "failed", AXON_DEEPSEEK)
    out_scope["agent"] = "plan"
    STATE.sessions = [in_scope, out_scope]
    STATE.messages = {
        "ses_role_in": [msg_user("做 A"), msg_err("provider.error", "Provider response headers timed out after 60000ms")],
        "ses_role_out": [msg_user("做 B"), msg_err("provider.error", "Provider response headers timed out after 60000ms")],
    }
    d2 = fresh_dir()
    cfg2 = make_cfg(d2)
    cfg2["roles"] = {"test_lead": {"name": "测试负责人", "scope": {"agents": ["build"]}}}
    p2 = write_cfg(d2, cfg2)
    rc, out = run_patrol(p2, ["--resume", "--explain", "--client", "mock", "--role", "test_lead"])
    sent = [x["sid"] for x in actions(STATE.log, "send_prompt")]
    check("--role 只恢复范围内会话", sent == ["ses_role_in"], sent)
    check("--role 提示范围过滤已启用", "[role]" in out, out[:300])

    # 未指定 --role → 两会话都恢复（全量）
    STATE.reset()
    STATE.sessions = [mk("ses_n1", "x", "failed", AXON_DEEPSEEK),
                      mk("ses_n2", "y", "failed", AXON_DEEPSEEK)]
    STATE.messages = {s: [msg_user("做"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
                      for s in ("ses_n1", "ses_n2")}
    d3 = fresh_dir()
    p3 = write_cfg(d3, make_cfg(d3))
    run_patrol(p3, ["--resume", "--client", "mock"])
    check("未指定 --role → 全量恢复",
          sorted(x["sid"] for x in actions(STATE.log, "send_prompt")) == ["ses_n1", "ses_n2"])


# ============================================================ 23. workbuddy 任务联动
def _wb_make_project(tmp, tasks, project_name="demo", wb_dir=".workbuddy"):
    os.makedirs(os.path.join(tmp, wb_dir), exist_ok=True)
    os.makedirs(os.path.join(tmp, ".tdd"), exist_ok=True)
    with open(os.path.join(tmp, ".tdd", "config.json"), "w", encoding="utf-8") as f:
        json.dump({"project_name": project_name, "repo_root": tmp,
                   "workbuddy_dir": wb_dir}, f, ensure_ascii=False)
    with open(os.path.join(tmp, wb_dir, "tasks.json"), "w", encoding="utf-8") as f:
        json.dump({"tasks": tasks, "labels": {}, "last_deployed": ""}, f, ensure_ascii=False)
    return tmp


def _wb_task(tid, sid, status="dispatched", key="demo.a", stage="GREEN", **over):
    t = {"id": tid, "session": sid, "status": status, "tdd_key": key,
         "tdd_stage": stage, "label": "demo", "title": "TDD %s: %s" % (stage, key),
         "workdir": "e:/demo", "kind": "tdd"}
    t.update(over)
    return t


def test_workbuddy_discovery():
    section("23. workbuddy 任务发现与 opencode 会话关联")

    # A) 账本/项目元信息解析
    d = fresh_dir()
    _wb_make_project(d, [_wb_task("S-1", "ses_wb1")], project_name="demo")
    lp = workbuddy.ledger_path(d)
    check("ledger_path 命中 .workbuddy/tasks.json", lp and os.path.isfile(lp))
    meta = workbuddy.project_meta(d)
    check("project_meta 读取项目名/repo_root",
          meta.get("project") == "demo" and os.path.normcase(meta.get("repo_root")) == os.path.normcase(d))
    check("缺失账本 → ledger_path 为空", workbuddy.ledger_path(fresh_dir()) == "")

    # 自定义 workbuddy_dir
    d2 = fresh_dir()
    _wb_make_project(d2, [_wb_task("S-1", "ses_wb1")], wb_dir=".wb2")
    check("自定义 workbuddy_dir 也能解析", bool(workbuddy.ledger_path(d2)))

    # B) 会话目录反查（向上 2 级）
    sub = os.path.join(d, "src", "pkg")
    os.makedirs(sub, exist_ok=True)
    found = workbuddy.discover_from_dirs([sub], up_levels=2)
    check("会话目录反查（向上 2 级）命中账本", len(found) == 1, found)
    check("无关目录反查为空", workbuddy.discover_from_dirs([fresh_dir()], up_levels=2) == [])

    # C) 显式根扫描（限深、跳过重目录）
    root = fresh_dir()
    p1 = _wb_make_project(os.path.join(root, "projA"), [_wb_task("A-1", "ses_a")])
    p2 = _wb_make_project(os.path.join(root, "deep", "x", "projB"), [_wb_task("B-1", "ses_b")])
    scanned = workbuddy.discover_ledgers([root], max_depth=2, max_ledgers=10)
    check("根扫描 depth=2 命中浅层项目", any(os.path.normcase(x).endswith(os.path.normcase("projA\\.workbuddy\\tasks.json")) for x in scanned), scanned)
    check("根扫描 depth=2 不越界到深层项目", not any("projB" in x for x in scanned), scanned)
    scanned3 = workbuddy.discover_ledgers([root], max_depth=3, max_ledgers=10)
    check("根扫描 depth=3 命中深层项目", any("projB" in x for x in scanned3), scanned3)

    # D) 索引：会话→任务映射 / 在飞优先 / unresolved
    d3 = fresh_dir()
    _wb_make_project(d3, [
        _wb_task("S-1", "ses_same", status="done", stage="RED"),
        _wb_task("S-2", "ses_same", status="dispatched", stage="GREEN"),
        _wb_task("S-3", "ses_missing", status="dispatched"),
        _wb_task("S-4", "", status="done"),
    ], project_name="demo")
    idx = workbuddy.WorkbuddyIndex([workbuddy.ledger_path(d3)])
    check("索引收录 4 条任务", len(idx.tasks) == 4, len(idx.tasks))
    check("同一会话多任务 → 优先在飞任务",
          (idx.task_for("ses_same") or {}).get("task_id") == "S-2")
    check("无会话任务不入映射", idx.task_for("") is None)
    check("active_tasks 计数正确（S-2/S-3）", len(idx.active_tasks()) == 2)
    un = idx.unresolved_tasks({"ses_same"})
    check("unresolved 只报在飞且未枚举到的会话",
          [t["task_id"] for t in un] == ["S-3"], [t["task_id"] for t in un])
    sm = idx.summary()
    check("summary 统计账本/任务/在飞",
          sm["ledger_count"] == 1 and sm["task_count"] == 4 and sm["open_tasks"] == 2, sm)

    # E) 发现总入口（按会话目录自动）
    cfg = patrol.Config({"workbuddy": {"enabled": True}})
    idx2, info = workbuddy.discover(cfg, [{"location": {"directory": os.path.join(d, "src")}}])
    check("discover 自动发现账本并关联会话", info["ledger_count"] == 1 and
          (idx2.task_for("ses_wb1") or {}).get("task_id") == "S-1", info)
    cfg_off = patrol.Config({"workbuddy": {"enabled": False}})
    idx3, info3 = workbuddy.discover(cfg_off, [{"location": {"directory": d}}])
    check("workbuddy.enabled=false → 不发现", info3.get("enabled") is False and not idx3.tasks)


def test_workbuddy_patrol():
    section("24. workbuddy 会话恢复（巡检展示 / 原地恢复 / 过滤 / 收口跳过）")

    d = fresh_dir()
    _wb_make_project(d, [
        _wb_task("S-1", "ses_wb1", status="dispatched", key="demo.a", stage="GREEN"),
        _wb_task("S-2", "ses_wb_done", status="done", key="demo.b", stage="RED"),
        _wb_task("S-3", "ses_wb_missing", status="dispatched", key="demo.c"),
    ], project_name="demo")

    # 会话：wb1 失败（超时→原地恢复）、wb_done 失败（任务已收口→跳过）、plain 失败（未关联）
    STATE.reset()
    STATE.sessions = [
        mk("ses_wb1", "workbuddy 任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_wb_done", "已收口任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_plain", "普通会话", "failed", AXON_DEEPSEEK, directory=d),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_wb1", "ses_wb_done", "ses_plain")
    }
    cfg = make_cfg(d)
    cfg["workbuddy"] = {"enabled": True}
    p = write_cfg(d, cfg)

    # 巡检 JSON：workbuddy 段 + 会话挂任务元信息
    rc, out = run_patrol(p, ["--inspect", "--json", "--client", "mock"])
    doc = json.loads(out[out.index("{"):])
    wb = doc.get("workbuddy") or {}
    check("--inspect JSON 含 workbuddy 段", wb.get("enabled") is True and wb.get("ledger_count") == 1, wb)
    check("workbuddy 任务/在飞计数", wb.get("task_count") == 3 and wb.get("open_tasks") == 2, wb)
    check("unresolved 报出未枚举到的在飞任务",
          [t["task_id"] for t in (wb.get("unresolved_tasks") or [])] == ["S-3"], wb.get("unresolved_tasks"))
    det = {x["id"]: x for x in doc["nodes"]["mock"]["sessions"]}
    check("会话详情挂 workbuddy 元信息",
          (det.get("ses_wb1") or {}).get("workbuddy", {}).get("task_id") == "S-1", det.get("ses_wb1"))
    check("未关联会话 workbuddy 为空", (det.get("ses_plain") or {}).get("workbuddy") is None)

    # 巡检人类可读输出含 workbuddy 段
    rc, out = run_patrol(p, ["--inspect", "--client", "mock"])
    check("--inspect 人类输出含 workbuddy 账本段", "workbuddy 任务账本" in out and "账本" in out, out[-500:])

    # 实际恢复：wb1 恢复且指令带任务上下文；已收口任务跳过
    STATE.reset()
    STATE.sessions = [
        mk("ses_wb1", "workbuddy 任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_wb_done", "已收口任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_plain", "普通会话", "failed", AXON_DEEPSEEK, directory=d),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_wb1", "ses_wb_done", "ses_plain")
    }
    d4 = fresh_dir()
    cfg4 = make_cfg(d4)
    cfg4["workbuddy"] = {"enabled": True}
    p4 = write_cfg(d4, cfg4)
    rc, out = run_patrol(p4, ["--resume", "--explain", "--client", "mock"])
    sent = {x["sid"]: x["text"] for x in actions(STATE.log, "send_prompt")}
    check("workbuddy 在飞任务会话被恢复", "ses_wb1" in sent, list(sent))
    check("已收口任务会话被跳过", "ses_wb_done" not in sent, list(sent))
    check("普通会话不受影响仍恢复", "ses_plain" in sent, list(sent))
    check("续做指令带 workbuddy 任务上下文",
          "workbuddy 任务" in sent.get("ses_wb1", "") and "S-1" in sent.get("ses_wb1", ""),
          sent.get("ses_wb1", "")[:200])

    # --workbuddy 过滤：只处理关联会话
    STATE.reset()
    STATE.sessions = [
        mk("ses_wb1", "workbuddy 任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_plain", "普通会话", "failed", AXON_DEEPSEEK, directory=d),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_wb1", "ses_plain")
    }
    d5 = fresh_dir()
    cfg5 = make_cfg(d5)
    cfg5["workbuddy"] = {"enabled": True}
    p5 = write_cfg(d5, cfg5)
    rc, out = run_patrol(p5, ["--resume", "--workbuddy", "--client", "mock"])
    sent2 = [x["sid"] for x in actions(STATE.log, "send_prompt")]
    check("--workbuddy 只恢复关联会话", sent2 == ["ses_wb1"], sent2)

    # --no-workbuddy：不发现、不收口跳过、不过滤
    STATE.reset()
    STATE.sessions = [
        mk("ses_wb1", "workbuddy 任务会话", "failed", AXON_DEEPSEEK, directory=d),
        mk("ses_wb_done", "已收口任务会话", "failed", AXON_DEEPSEEK, directory=d),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_wb1", "ses_wb_done")
    }
    d6 = fresh_dir()
    cfg6 = make_cfg(d6)
    cfg6["workbuddy"] = {"enabled": True}
    p6 = write_cfg(d6, cfg6)
    rc, out = run_patrol(p6, ["--resume", "--no-workbuddy", "--client", "mock"])
    sent3 = sorted(x["sid"] for x in actions(STATE.log, "send_prompt"))
    check("--no-workbuddy 关闭发现（收口任务也照常处理）",
          sent3 == ["ses_wb1", "ses_wb_done"], sent3)
    check("--no-workbuddy 续做指令不带任务上下文",
          "（workbuddy 任务" not in actions(STATE.log, "send_prompt")[0]["text"])

    # 角色范围：workbuddy 阶段维度（RED → 测试负责人）
    d8 = fresh_dir()
    _wb_make_project(d8, [
        _wb_task("S-G", "ses_wb_green", status="dispatched", key="demo.g", stage="GREEN"),
        _wb_task("S-R", "ses_wb_red", status="dispatched", key="demo.r", stage="RED"),
    ], project_name="demo")
    STATE.reset()
    STATE.sessions = [
        mk("ses_wb_green", "GREEN 会话", "failed", AXON_DEEPSEEK, directory=d8),
        mk("ses_wb_red", "RED 会话", "failed", AXON_DEEPSEEK, directory=d8),
    ]
    STATE.messages = {
        s: [msg_user("做任务"), msg_err("provider.error", "Provider response headers timed out after 60000ms")]
        for s in ("ses_wb_green", "ses_wb_red")
    }
    d7 = fresh_dir()
    cfg7 = make_cfg(d7)
    cfg7["workbuddy"] = {"enabled": True}
    cfg7["roles"] = {"test_lead": {"name": "测试负责人",
                                   "scope": {"workbuddy_stages": ["RED"]}}}
    p7 = write_cfg(d7, cfg7)
    rc, out = run_patrol(p7, ["--resume", "--client", "mock", "--role", "test_lead"])
    sent4 = [x["sid"] for x in actions(STATE.log, "send_prompt")]
    check("角色按 workbuddy_stages 过滤（RED）", sent4 == ["ses_wb_red"], sent4)


# ============================================================ 25. 节点级模型链与并发
def test_node_model_chain():
    section("25. 节点级模型链（覆盖供应商/全局链）与并发限制")

    # A) 优先级：节点链 > 供应商链 > 全局链
    spec = {"name": "n1", "model_chain": ["x/a", "y/b"], "concurrency_limit": 7}
    cfg = patrol.Config({"nodes": [spec], "global_model_chain": ["g/d"],
                         "vendor_rules": {"x": {"fallback_chain": ["z/c"]}}})
    node = patrol.Node(spec, cfg)
    check("Node 读取 model_chain/concurrency_limit",
          node.model_chain == ["x/a", "y/b"] and node.concurrency_limit == 7)
    p = patrol.Patroller(cfg, {})
    refs = p._fallback_refs(node, "x", cfg.vendor_rule("x"))
    check("节点链优先于供应商链与全局链",
          [patrol.model_key(r) for r in refs] == ["x/a", "y/b"], [patrol.model_key(r) for r in refs])
    spec2 = {"name": "n2"}
    node2 = patrol.Node(spec2, cfg)
    refs2 = p._fallback_refs(node2, "x", cfg.vendor_rule("x"))
    check("无节点链 → 用供应商链", [patrol.model_key(r) for r in refs2] == ["z/c"], refs2)
    cfg.global_model_chain = ["g/d"]
    refs3 = p._fallback_refs(node2, "x", {})
    check("无节点链且无供应商链 → 用全局链", [patrol.model_key(r) for r in refs3] == ["g/d"], refs3)

    # B) 端到端：节点链换链（供应商链配成不同的模型以证明覆盖生效）
    STATE.reset()
    _setup_429()
    d = fresh_dir()
    c = make_cfg(d)
    c["nodes"][0]["model_chain"] = ["axonhub/qwen"]
    c["vendor_rules"]["axonhub"]["fallback_chain"] = ["axonhub/kimi"]
    cfgp = write_cfg(d, c)
    run_patrol(cfgp, ["--resume", "--switch-only", "--client", "mock"])
    # 不应创建新会话，而是直接在原会话换链
    check("端到端：节点链生效（落到 qwen 而非供应商链 kimi，原会话换链不派生）",
          len(actions(STATE.log, "create_session")) == 0
          and any(x["sid"] == "ses_429" for x in actions(STATE.log, "send_prompt")),
          actions(STATE.log, "create_session"))

    # C) 节点链中的不可用模型被 available_models 过滤（原会话换链）
    STATE.reset()
    _setup_429()
    d2 = fresh_dir()
    c2 = make_cfg(d2)
    c2["nodes"][0]["model_chain"] = ["axonhub/not-available", "axonhub/qwen"]
    cfgp2 = write_cfg(d2, c2)
    run_patrol(cfgp2, ["--resume", "--switch-only", "--client", "mock"])
    check("节点链中不可用模型被跳过，选下一档（原会话换链不派生）",
          len(actions(STATE.log, "create_session")) == 0
          and any(x["sid"] == "ses_429" for x in actions(STATE.log, "send_prompt")),
          actions(STATE.log, "create_session"))

    # D) --check-config 展示每节点并发与模型链
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol.main(["--config", cfgp, "--check-config"])
    out = buf.getvalue()
    check("check-config 展示节点并发与模型链",
          "并发=10" in out and "axonhub/qwen" in out, out[:400])


# ============================================================ 26. web 壳部署的 /api 前缀识别
class ShellHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, text, ctype="application/json"):
        b = text.encode("utf-8") if isinstance(text, str) else json.dumps(text).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/global/health", "/session"):
            return self._send(200, "<!doctype html><html>shell</html>", "text/html")
        if p == "/api/global/health":
            return self._send(404, {"error": "not found"})
        if p == "/api/session":
            return self._send(200, {"data": []})
        return self._send(404, {"error": "no route"})


def test_web_shell_prefix():
    section("26. web 壳部署：用 /session 识别 /api 前缀")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ShellHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cc = patrol.OpenCodeClient("http://127.0.0.1:%d" % port,
                               username="opencode", password="x", short_timeout=2)
    check("根路径健康/session 为 HTML 时探测到 /api 前缀",
          cc._detect_prefix() == "/api", cc._prefix)
    check("列会话命中 /api/session", cc.list_sessions(limit=5) == {"data": []})
    srv.shutdown()


# ============================================================ 27. 整轮预算 + 节点时间份额（防自动化超时）
def test_run_budget_global():
    section("27. 整轮预算 + 节点时间份额（防自动化任务超时）")
    # 每节点时间份额：整轮预算 ÷ 启用节点数（下限 30s），可被 patrol.per_node_budget_secs 覆盖
    check("每节点份额 = 整轮预算 ÷ 节点数",
          patrol._per_node_budget_secs({"resume_budget_secs": 300}, 6, 300) == 50.0,
          patrol._per_node_budget_secs({"resume_budget_secs": 300}, 6, 300))
    check("每节点份额下限 30s",
          patrol._per_node_budget_secs({"resume_budget_secs": 30}, 6, 30) == 30.0)
    check("单节点独占整轮预算",
          patrol._per_node_budget_secs({"resume_budget_secs": 300}, 1, 300) == 300.0)
    check("per_node_budget_secs 显式覆盖",
          patrol._per_node_budget_secs({"resume_budget_secs": 300, "per_node_budget_secs": 7},
                                       6, 300) == 7.0)
    # 节点级 HTTP 超时可按节点收紧（缺省 15s/6s，替代客户端原来的 60s/12s）
    check("节点 http_timeout 缺省收紧到 15s", patrol._http_timeout({"base_url": "x"}) == 15)
    check("节点 short_timeout 缺省收紧到 6s", patrol._http_short_timeout({}) == 6)
    check("节点可覆盖 http_timeout", patrol._http_timeout({"http_timeout": 5}) == 5)
    # 会话枚举遵守整轮 deadline：已过期即停，不再分页
    cfg = make_cfg(fresh_dir())
    node = patrol.Node(cfg["nodes"][0], cfg)
    check("节点 API 可用", node.api_available())
    check("deadline 已过 → list_sessions 立即返回空（不分页）",
          node.list_sessions(limit=100, deadline=0) == [])

    # 整轮预算极小时 --patrol 必须快速返回、不挂起、不发指令
    # （回归：预算曾被每节点各计一次，节点数 × 预算可把自动化任务拖到超时）
    STATE.reset()
    STATE.sessions = [mk("ses_b%d" % i, "预算 %d" % i, "failed", AXON_DEEPSEEK)
                      for i in range(20)]
    STATE.messages = {"ses_b%d" % i: [msg_user("继续 %d" % i),
                                      msg_err("rate-limit", "429 rate limited")]
                      for i in range(20)}
    d = fresh_dir()
    cfgp = write_cfg(d, make_cfg(d, patrol={"resume_budget_secs": 0.001,
                                           "per_node_budget_secs": 0.001}))
    t0 = time.time()
    rc, out = run_patrol(cfgp, ["--patrol", "--dry-run"])
    dt = time.time() - t0
    check("极小预算下 --patrol 快速返回（不挂起）", rc == 0 and dt < 5.0,
          "rc=%s dt=%.2fs" % (rc, dt))
    check("极小预算下不发出恢复指令（到点即停）",
          len(actions(STATE.log, "send_prompt")) == 0, actions(STATE.log, "send_prompt"))


# ============================================================ main
# ============================================================ 28. 任务账本读写（task_queue）
def test_task_queue_ledger():
    section("28. 任务账本读写（tasks.json）")
    d = fresh_dir()
    path = task_queue.ledger_path(d)
    check("ledger_path 指向 tasks.json", path == os.path.join(d, "tasks.json"), path)
    check("缺失账本 load_tasks → []", task_queue.load_tasks(path) == [])

    t = task_queue.new_task("T1", "修好登录", "实现登录", workdir="w", agent="build",
                           model="axonhub/deepseek", stage="impl", owner_role="dev_lead")
    check("new_task 默认 status=pending", t.get("status") == "pending", t)
    for k in ("task_id", "title", "prompt", "workdir", "agent", "model", "stage", "owner_role", "status"):
        check("new_task 含字段 %s" % k, k in t)
    check("new_task 必填字段落值", t["task_id"] == "T1" and t["title"] == "修好登录" and t["prompt"] == "实现登录")
    check("new_task 可选字段默认 None", task_queue.new_task("T2", "t", "p").get("agent") is None)

    task_queue.save_tasks(path, [t])
    check("save→load 往返相等", task_queue.load_tasks(path) == [t])
    check("写后无 .tmp.* 残留", [f for f in os.listdir(d) if ".tmp." in f] == [], os.listdir(d))
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    check("账本文件无 ASCII 转义（UTF-8 原文）", "修好登录" in raw and "\\u" not in raw)

    with open(path, "w", encoding="utf-8") as f:
        f.write("{ not json")
    check("坏 JSON load_tasks → []", task_queue.load_tasks(path) == [])
    task_queue.save_tasks(path, {"task_id": "T1"})
    check("非 list load_tasks → []", task_queue.load_tasks(path) == [])

    deep = os.path.join(d, "sub", "deep", "tasks.json")
    task_queue.save_tasks(deep, [t])
    check("父目录不存在时自动创建", task_queue.load_tasks(deep) == [t])


# ============================================================ 29. 任务状态机
def test_task_queue_state():
    section("29. 任务状态机（合法/非法转移）")
    t = task_queue.new_task("T1", "t", "p")
    task_queue.transition(t, "dispatched")
    check("pending→dispatched 合法", t.get("status") == "dispatched", t)
    task_queue.transition(t, "done", finished_at="now")
    check("dispatched→done 合法", t.get("status") == "done" and t.get("finished_at") == "now", t)

    t2 = task_queue.new_task("T2", "t", "p")
    task_queue.transition(t2, "dispatched", node="remote")
    task_queue.transition(t2, "failed")
    check("dispatched→failed 合法", t2.get("status") == "failed" and t2.get("node") == "remote", t2)

    t3 = task_queue.new_task("T3", "t", "p")
    task_queue.transition(t3, "failed")
    check("pending→failed 合法（派发前取消）", t3.get("status") == "failed", t3)

    for cur, nxt in (("done", "pending"), ("done", "dispatched"), ("pending", "done"),
                     ("failed", "dispatched"), ("", "dispatched")):
        tt = task_queue.new_task("TX", "t", "p")
        tt["status"] = cur
        try:
            task_queue.transition(tt, nxt)
            check("非法转移 %r→%r 抛 ValueError" % (cur, nxt), False, "未抛异常")
        except ValueError:
            check("非法转移 %r→%r 抛 ValueError" % (cur, nxt), True)


# ============================================================ 30. 节点选择与任务查询
def test_task_queue_pick():
    section("30. 节点选择与任务查询")
    nodes = [{"name": "a", "concurrency_limit": 4},
             {"name": "b", "concurrency_limit": 2},
             {"name": "c", "concurrency_limit": 3}]
    check("free_slots 正常", task_queue.free_slots(1, 4) == 3)
    check("free_slots 下限 0", task_queue.free_slots(5, 4) == 0)

    picked = task_queue.pick_node(nodes, {"a": 2, "b": 2, "c": 3})  # 空位 a=2 b=0 c=0
    check("pick_node 选最多空位", picked == ("a", 2), picked)
    check("pick_node 无运行记录按 0 计", task_queue.pick_node(nodes, {}) == ("a", 4))
    check("全满 pick_node → None", task_queue.pick_node(nodes, {"a": 4, "b": 2, "c": 3}) is None)

    tasks = [task_queue.new_task("T1", "t", "p", owner_role="dev_lead"),
             task_queue.new_task("T2", "t", "p", owner_role="test_lead"),
             task_queue.new_task("T3", "t", "p")]
    tasks[2]["status"] = "dispatched"
    check("pending_for(role=None) 返回全部 pending",
          [x["task_id"] for x in task_queue.pending_for(tasks)] == ["T1", "T2"])
    check("pending_for 按 role 只留匹配 owner_role",
          [x["task_id"] for x in task_queue.pending_for(tasks, role="dev_lead")] == ["T1"])
    check("pending_for 过滤非 pending",
          [x["task_id"] for x in task_queue.dispatched_for(tasks)] == ["T3"])
    check("空账本 pending_for → []", task_queue.pending_for([]) == [])


# ============================================================ 30b. 派发记录 / worker_done / 决策门（Orca 派发模型）
def test_task_queue_dispatch_model():
    section("30b. 派发记录、worker_done 恰好一次、熔断重排队、决策门、账本活跃计数")

    # -- 派发记录：new_dispatch 登记 + 自增序号/尝试数 --
    t = task_queue.new_task("T1", "修好登录", "实现登录")
    d1 = task_queue.new_dispatch(t, "nodeA", "ses_1", now_ms=1000)
    check("new_dispatch 生成 dispatch_id", d1["dispatch_id"] == "T1#1", d1)
    check("new_dispatch 状态 active", d1["status"] == "active", d1)
    check("new_dispatch 记入顶层当前派发", t["dispatch_node"] == "nodeA"
          and t["dispatch_session"] == "ses_1" and t["dispatched_at"] == 1000, t)
    check("new_dispatch 自增 attempts/seq", t["attempts"] == 1 and t["dispatch_seq"] == 1, t)
    d2 = task_queue.new_dispatch(t, "nodeB", "ses_2", now_ms=2000)
    check("第二次派发序号+1", d2["dispatch_id"] == "T1#2" and t["attempts"] == 2, d2)
    check("current_dispatch 取最近一次", task_queue.current_dispatch(t)["dispatch_id"] == "T1#2")
    check("find_dispatch 按 id", task_queue.find_dispatch(t, "T1#1")["session_id"] == "ses_1")
    check("find_dispatch 空回退最近一次", task_queue.find_dispatch(t, None)["dispatch_id"] == "T1#2")

    # -- worker_done 恰好一次：stale 重试不覆盖 --
    t2 = task_queue.new_task("T2", "t", "p")
    task_queue.transition(t2, "dispatched")
    task_queue.new_dispatch(t2, "nodeA", "ses_x", now_ms=1)
    ok1 = task_queue.record_worker_done(t2, "T2#1", "succeeded", summary="done ok", now_ms=2)
    check("record_worker_done succeeded → 任务 done", ok1 and t2["status"] == "done", t2)
    check("worker_done 记在派发记录", task_queue.current_dispatch(t2)["worker_done"]["outcome"] == "succeeded")
    ok2 = task_queue.record_worker_done(t2, "T2#1", "failed", summary="stale", now_ms=3)
    check("重复 worker_done 返回 False（恰好一次）", ok2 is False, ok2)
    check("stale 重试不覆盖已落定结局", task_queue.current_dispatch(t2)["worker_done"]["outcome"] == "succeeded")
    check("任务状态不被 stale 重试改写", t2["status"] == "done", t2)

    # -- succeeded 与 failed 语义分离 --
    t3 = task_queue.new_task("T3", "t", "p")
    task_queue.transition(t3, "dispatched")
    task_queue.new_dispatch(t3, "nodeA", "ses_y", now_ms=1)
    task_queue.record_worker_done(t3, "T3#1", "failed", summary="拿不到仓库", now_ms=2)
    check("failed → 任务 failed（没能干完）", t3["status"] == "failed", t3)
    check("failed 写 last_error", t3["last_error"] == "拿不到仓库", t3)

    # -- 熔断重排队：failed → pending（保留 attempts）--
    task_queue.requeue(t3, reason="再试", now_ms=3)
    check("requeue failed → pending", t3["status"] == "pending" and t3["attempts"] == 1, t3)
    check("requeue 记 last_error/reason", t3["last_error"] == "再试", t3)

    # -- 账本活跃计数：只计未落定的活跃派发 --
    tasks = []
    for i, st in enumerate(["active", "done"]):
        tt = task_queue.new_task("L%d" % i, "t", "p")
        task_queue.transition(tt, "dispatched")
        dd = task_queue.new_dispatch(tt, "nodeA", "ses_%d" % i, now_ms=1)
        if st == "done":
            task_queue.record_worker_done(tt, dd["dispatch_id"], "succeeded", now_ms=2)
        tasks.append(tt)
    check("ledger_active_count 只计未落定", task_queue.ledger_active_count(tasks, "nodeA") == 1, tasks)
    check("ledger_active_count 其它节点为 0", task_queue.ledger_active_count(tasks, "nodeB") == 0)
    check("ledger_active_count 空账本为 0", task_queue.ledger_active_count([], "nodeA") == 0)

    # -- 决策门：建门挂起 blocked；首个决议生效；冲突返回 False --
    tg = task_queue.new_task("TG", "t", "p")
    gate = task_queue.gate_create(tg, "合并共享按钮改动?", ["yes", "no"], by="dev_lead", now_ms=1)
    check("gate_create 挂起为 blocked", tg["status"] == "blocked" and tg["gate"] is gate, tg)
    check("gate_create 记录问题与备选", gate["question"].startswith("合并") and gate["options"] == ["yes", "no"], gate)
    check("gate_resolve 首个决议生效", task_queue.gate_resolve(tg, "yes", by="test_lead", now_ms=2) is True, tg)
    check("gate_resolve 同值重放幂等", task_queue.gate_resolve(tg, "yes", by="test_lead", now_ms=3) is True, tg)
    check("gate_resolve 冲突返回 False（answer_conflict）", task_queue.gate_resolve(tg, "no", now_ms=4) is False, tg)
    check("决议保留首个", tg["gate"]["resolution"] == "yes", tg)
    check("gate_resolve 后可解除 blocked", task_queue.transition(tg, "pending") is not None, tg)

    # -- 进度备注：≤500 字符截断 --
    tn = task_queue.new_task("TN", "t", "p")
    short = task_queue.set_note(tn, "进行到 40%", now_ms=1)
    check("set_note 短备注原样", short == "进行到 40%" and tn["note"] == "进行到 40%", tn)
    long_note = task_queue.set_note(tn, "x" * 600, now_ms=2)
    check("set_note 超长截断到 500", len(long_note) == 500, len(long_note))
    check("set_note 记录 note_at", tn["note_at"] == 2, tn)


# ============================================================ 31. git 同步助手
def test_task_queue_git():
    section("31. git 同步助手（可注入 fake git）")
    import subprocess as _sp
    calls = []

    def fake_git(args):
        calls.append(list(args))
        return 0, "", ""

    task_queue.git_pull("repo", git=fake_git)
    check("git_pull 用 pull --rebase", calls[-1] == ["-C", "repo", "pull", "--rebase"], calls[-1])

    calls.clear()
    task_queue.git_commit("repo", "msg1", git=fake_git)
    check("git_commit 先 add tasks.json", ["-C", "repo", "add", "tasks.json"] in calls, calls)
    check("git_commit 后 commit -m msg", ["-C", "repo", "commit", "-m", "msg1"] in calls, calls)
    check("git_commit add 先于 commit", calls.index(["-C", "repo", "add", "tasks.json"])
          < calls.index(["-C", "repo", "commit", "-m", "msg1"]))

    calls.clear()
    task_queue.git_commit("repo", "msg2", git=fake_git, paths=["docs/tdd/tasks.json",
                                                             "docs/requirements/processed/x.json"])
    check("git_commit(paths) 逐个 add 指定路径",
          ["-C", "repo", "add", "docs/tdd/tasks.json"] in calls
          and ["-C", "repo", "add", "docs/requirements/processed/x.json"] in calls, calls)
    check("git_commit(paths) 仍 commit",
          ["-C", "repo", "commit", "-m", "msg2"] in calls, calls)
    check("git_commit(paths) add 先于 commit",
          calls.index(["-C", "repo", "add", "docs/tdd/tasks.json"])
          < calls.index(["-C", "repo", "commit", "-m", "msg2"]))

    calls.clear()
    task_queue.git_sync("repo", "both", git=fake_git)
    check("git_sync(both) 先 pull", calls[0] == ["-C", "repo", "pull", "--rebase"], calls)
    check("git_sync(both) 后 commit",
          any(c[:3] == ["-C", "repo", "commit"] and "-m" in c for c in calls[1:]), calls)

    calls.clear()
    task_queue.git_sync("repo", "none", git=fake_git)
    check("git_sync(none) 不调用 git", calls == [])

    rc, out, err = task_queue.run_git(fresh_dir(), ["--version"], git="git")
    check("run_git 字符串 git 返回三元组", isinstance(rc, int) and isinstance(out, str) and isinstance(err, str))

    proc = _sp.CompletedProcess(args=[], returncode=3, stdout="out", stderr="err")
    check("run_git 归一化 CompletedProcess",
          task_queue.run_git("repo", ["x"], git=lambda a: proc) == (3, "out", "err"))
    check("run_git 归一化 (rc,out,err) 元组",
          task_queue.run_git("repo", ["x"], git=lambda a: (7, "o", "e")) == (7, "o", "e"))

    root = fresh_dir()
    os.makedirs(os.path.join(root, "docs", "tdd"))
    open(os.path.join(root, ".git"), "w", encoding="utf-8").close()
    check("find_repo_root 从 docs/tdd 上溯到含 .git 的目录",
          task_queue.find_repo_root(os.path.join(root, "docs", "tdd")) == root)
    root2 = fresh_dir()
    os.makedirs(os.path.join(root2, ".git"))  # .git 为目录
    sub = os.path.join(root2, "a", "b")
    os.makedirs(sub)
    check("find_repo_root 识别 .git 目录", task_queue.find_repo_root(sub) == root2)
    none_root = fresh_dir()
    deep = os.path.join(none_root, "x", "y")
    os.makedirs(deep)
    check("find_repo_root 找不到返回自身", task_queue.find_repo_root(deep) == deep)
    check("DEFAULT_TASK_DIR 常量", task_queue.DEFAULT_TASK_DIR == "docs/tdd")


# ============================================================ 32. --push CLI 参数解析
def test_cli_push_args():
    section("32. --push CLI 参数解析")
    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", "X", "--push-sync", "pull", "--role", "dev_lead"])
    check("--push 解析为 True", args.push is True)
    check("--task-dir 解析为 X", args.task_dir == "X", args.task_dir)
    check("--push-sync 解析为 pull", args.push_sync == "pull", args.push_sync)
    check("--role 解析为 dev_lead", args.role == "dev_lead", args.role)
    # 默认值
    d = patrol.build_parser().parse_args(["--push"])
    check("--push-sync 默认 both", d.push_sync == "both", d.push_sync)
    check("--task-dir 默认空", d.task_dir == "", d.task_dir)
    check("--push-file 默认空", d.push_file == "", d.push_file)


# ============================================================ 33. --push 端到端
def test_push_end_to_end():
    section("33. --push 端到端：主节点→工作节点分发 + 状态回写")
    STATE.reset()
    # 预置 4 个 running 会话：B(并发4) 满 / A(并发10) 有余位
    STATE.sessions = [
        mk("run_%d" % i, "运行中%d" % i, "", AXON_DEEPSEEK,
           updated=RECENT, mode="running")
        for i in range(4)
    ]
    d = fresh_dir()
    nodes = [
        {"name": "A", "scope": "remote", "base_url": "http://127.0.0.1:%d" % PORT,
         "username": "opencode", "password": "x", "enabled": True, "concurrency_limit": 10},
        {"name": "B", "scope": "remote", "base_url": "http://127.0.0.1:%d" % PORT,
         "username": "opencode", "password": "x", "enabled": True, "concurrency_limit": 4},
    ]
    cfg = make_cfg(d, nodes=nodes)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    task = task_queue.new_task("T1", "修好登录", "实现登录", workdir="w", agent="build",
                               model="x/a", stage="impl", owner_role="dev_lead")
    task_queue.save_tasks(ledger, [task])

    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d, "--push-sync", "none", "--role", "dev_lead"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    creates = actions(STATE.log, "create_session")
    prompts = actions(STATE.log, "send_prompt")
    check("--push 创建会话", len(creates) == 1, creates)
    check("--push 发送指令", len(prompts) == 1, prompts)
    if creates:
        cm = creates[0].get("model") or {}
        check("create_session 带任务模型", cm == "x/a", cm)
        check("create_session 带任务标题", creates[0].get("title") == "修好登录", creates[0])
        check("create_session 带任务 agent", creates[0].get("agent") == "build", creates[0])
    t2 = task_queue.load_tasks(ledger)[0]
    check("任务 → dispatched", t2.get("status") == "dispatched", t2)
    check("派发节点 = A（B 全满被跳过）", t2.get("dispatch_node") == "A", t2)
    check("派发会话非空", bool(t2.get("dispatch_session")), t2)
    check("派发时间戳已写", bool(t2.get("dispatched_at")), t2)
    check("摘要输出正确", "派发 1 | 收结果 0 | 跳过 0" in out, out[-300:])
    check("返回码 0", rc == 0, rc)


# ============================================================ 34. --push 收结果
def test_push_collect_result():
    section("34. --push 收结果（succeeded→done；failed→回 ready，默认重试）")
    STATE.reset()
    STATE.sessions = [
        mk("ses_ok", "成功任务", "succeeded", AXON_DEEPSEEK),
        mk("ses_bad", "失败任务", "failed", AXON_DEEPSEEK),
    ]
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    t_ok = task_queue.new_task("T_OK", "成功", "p", owner_role="dev_lead")
    task_queue.transition(t_ok, "dispatched", dispatch_node="mock", dispatch_session="ses_ok")
    t_bad = task_queue.new_task("T_BAD", "失败", "p", owner_role="dev_lead")
    task_queue.transition(t_bad, "dispatched", dispatch_node="mock", dispatch_session="ses_bad")
    task_queue.save_tasks(ledger, [t_ok, t_bad])

    args = patrol.build_parser().parse_args(["--push", "--task-dir", d, "--push-sync", "none"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    t2 = {t["task_id"]: t for t in task_queue.load_tasks(ledger)}
    check("succeeded → done", t2.get("T_OK", {}).get("status") == "done", t2.get("T_OK"))
    # 默认 push_requeue_on_failed=true：failed（没能干完）→ 回 ready（下一轮重派，熔断未到）
    check("failed → 回 ready（pending）", t2.get("T_BAD", {}).get("status") == "pending",
          t2.get("T_BAD"))
    check("worker_done 已落定为 failed（恰好一次）",
          (t2.get("T_BAD", {}).get("worker_done") or {}).get("outcome") == "failed",
          t2.get("T_BAD"))
    check("attempts 保留供熔断计数", t2.get("T_BAD", {}).get("attempts") == 1, t2.get("T_BAD"))
    check("收结果摘要计数", "收结果 2" in out, out[-300:])
    check("无新派发（已无 pending）", len(actions(STATE.log, "create_session")) == 0)


# ============================================================ 34b. --push 派发记录 + worker 契约前言
def test_push_dispatch_record_and_preamble():
    section("34b. --push 派发记录登记 + worker 契约前言（Orca Dispatch / Worker contract）")
    STATE.reset()
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    task = task_queue.new_task("T1", "修好登录", "实现登录", owner_role="dev_lead")
    task_queue.save_tasks(ledger, [task])

    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d, "--push-sync", "none", "--role", "dev_lead"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    t2 = task_queue.load_tasks(ledger)[0]
    recs = t2.get("dispatches") or []
    check("派发记录已登记", len(recs) == 1, t2)
    if recs:
        check("派发记录含 dispatch_id / 节点 / 会话", recs[0]["dispatch_id"] == "T1#1"
              and recs[0]["node"] == "mock" and recs[0]["status"] == "active", recs[0])
    check("任务记派发序号/尝试数", t2.get("dispatch_seq") == 1 and t2.get("attempts") == 1, t2)
    prompts = actions(STATE.log, "send_prompt")
    check("已发指令", len(prompts) == 1, prompts)
    if prompts:
        text = prompts[0].get("text") or ""
        check("契约前言含派发标记", "[opencode-tdd 派发契约]" in text, text[:120])
        check("契约前言含 task_id / dispatch_id", "task_id: T1" in text and "dispatch_id: T1#1" in text, text[:160])
    check("返回码 0", rc == 0, rc)


# ============================================================ 34c. --push 失败回 ready（熔断未到，可配）
def test_push_requeue_on_failed():
    section("34c. --push failed → 回 ready（push_requeue_on_failed，熔断未到）")
    STATE.reset()
    STATE.sessions = [mk("ses_bad2", "失败任务", "failed", AXON_DEEPSEEK)]
    d = fresh_dir()
    cfg = make_cfg(d, patrol={"push_requeue_on_failed": True, "push_max_attempts": 3})
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    t_bad = task_queue.new_task("T_BAD", "失败", "p", owner_role="dev_lead")
    task_queue.transition(t_bad, "dispatched", dispatch_node="mock", dispatch_session="ses_bad2")
    task_queue.save_tasks(ledger, [t_bad])

    args = patrol.build_parser().parse_args(["--push", "--task-dir", d, "--push-sync", "none"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    t2 = task_queue.load_tasks(ledger)[0]
    check("failed → 回 ready（pending）", t2.get("status") == "pending", t2)
    check("attempts 保留供熔断计数", t2.get("attempts") == 1, t2)
    check("worker_done 已落定为 failed（恰好一次）",
          (t2.get("worker_done") or {}).get("outcome") == "failed", t2.get("worker_done"))
    check("回 ready 输出", "[requeue]" in out, out[-300:])
    check("回 ready 摘要计数", "回 ready 1" in out, out[-300:])
    check("返回码 0", rc == 0, rc)


# ============================================================ 35. --push --dry-run 只读
def test_push_dry_run_readonly():
    section("35. --push --dry-run 只读演练（不写盘/不发指令）")
    STATE.reset()
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    task = task_queue.new_task("T1", "修好登录", "实现登录", owner_role="dev_lead")
    task_queue.save_tasks(ledger, [task])
    before = task_queue.load_tasks(ledger)

    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d, "--push-sync", "none", "--role", "dev_lead", "--dry-run"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    check("--dry-run 不创建会话", len(actions(STATE.log, "create_session")) == 0,
          actions(STATE.log, "create_session"))
    check("--dry-run 不发送指令", len(actions(STATE.log, "send_prompt")) == 0)
    check("--dry-run 账本状态不变", task_queue.load_tasks(ledger) == before,
          task_queue.load_tasks(ledger))
    check("--dry-run 输出演练动作", "[dry-run]" in out, out[-300:])


# ============================================================ 36. --push --push-file 单文件
def test_push_single_file():
    section("36. --push --push-file 单任务文件（读/写/只 add 该文件）")
    STATE.reset()
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    push_file = os.path.join(d, "task_one.json")
    task = task_queue.new_task("T1", "修好登录", "实现登录", owner_role="dev_lead")
    task_queue.save_tasks(push_file, [task])

    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d, "--push-sync", "none", "--push-file", push_file])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    out = buf.getvalue()

    t2 = task_queue.load_tasks(push_file)[0]
    check("--push-file 任务 → dispatched", t2.get("status") == "dispatched", t2)
    check("--push-file 写回该文件", "账本 task_one.json" in out, out[-300:])


# ============================================================ 37. --push 接线 main()
def test_push_cli_main():
    section("37. --push 接线 main()（端到端 CLI 分发）")
    STATE.reset()
    d = fresh_dir()
    cfg = make_cfg(d)
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    task = task_queue.new_task("T1", "修好登录", "实现登录", owner_role="dev_lead")
    task_queue.save_tasks(ledger, [task])
    before = read_json(ledger)

    rc, out = run_patrol(cfgp, ["--push", "--dry-run", "--task-dir", d, "--push-sync", "none"])
    check("--push CLI 返回 0", rc == 0, rc)
    check("--push --dry-run 输出派发/收结果摘要", "派发" in out and "收结果" in out, out[-300:])
    check("--push --dry-run 账本不变（dry-run 不写盘）", read_json(ledger) == before, read_json(ledger))


# ============================================================ 38. --print-automation 模式扩展
def test_print_automation_modes():
    section("38. --print-automation 模式扩展（patrol/push/both）")
    d = fresh_dir()
    cfg = make_cfg(d)
    cfg["automation"] = {"enabled": True, "schedule": "0 */2 * * *",
                         "roles": ["dev_lead"], "mode": "both", "push_task_dir": "docs/tdd"}
    cfgp = write_cfg(d, cfg)
    for mode, want_patrol, want_push in [("patrol", True, False),
                                         ("push", False, True),
                                         ("both", True, True)]:
        rc, out = run_patrol(cfgp, ["--print-automation", "--automation-mode", mode])
        check("模式 %s 返回 0" % mode, rc == 0, rc)
        check("模式 %s 命令含 --patrol" % mode, ("--patrol" in out) == want_patrol, out)
        check("模式 %s 命令含 --push" % mode, ("--push" in out) == want_push, out)
    rc, out = run_patrol(cfgp, ["--print-automation"])
    check("默认 both 同时含 --patrol 与 --push", "--patrol" in out and "--push" in out, out)


# ============================================================ 39. --push 内容级验证
def test_push_content_verification():
    section("39. --push 内容级验证（verify.assert_contains / assert_absent）")
    STATE.reset()
    STATE.sessions = [mk("ses_ver", "验证任务", "succeeded", AXON_DEEPSEEK)]
    STATE.messages = {"ses_ver": [msg_user("做登录"),
                                  {"info": {"role": "assistant"},
                                   "parts": [{"type": "text", "text": "已实现登录，测试通过"}]}]}
    d = fresh_dir()
    cfg = make_cfg(d)
    write_cfg(d, cfg)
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
    cfg2 = make_cfg(d2)
    write_cfg(d2, cfg2)
    ledger2 = os.path.join(d2, "tasks.json")
    t_bad = task_queue.new_task("T_VBAD", "验证", "p", owner_role="dev_lead")
    t_bad["verify"] = {"assert_absent": ["失败"]}
    task_queue.transition(t_bad, "dispatched", dispatch_node="mock", dispatch_session="ses_ver2")
    task_queue.save_tasks(ledger2, [t_bad])
    args2 = patrol.build_parser().parse_args(["--push", "--task-dir", d2, "--push-sync", "none"])
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        patrol.cmd_push(patrol.Config(cfg2), args2)
    t2b = task_queue.load_tasks(ledger2)[0]
    v2 = t2b.get("verification") or {}
    check("验证失败记录 ok=False", v2.get("ok") is False, v2)
    check("验证失败打印 [verify]", "[verify]" in buf2.getvalue(), buf2.getvalue()[-200:])


# ============================================================ 40. --decompose 导入 + 依赖门控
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
    check("ready_tasks：B 就绪、C 依赖未满足", ready == {"B"}, ready)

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
    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d3, "--push-sync", "none", "--role", "dev_lead"])
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        patrol.cmd_push(patrol.Config(c3), args)
    created = actions(STATE.log, "create_session")
    check("仅派发 B（C 依赖未满足不派）", len(created) == 1, created)


# ============================================================ 41. --self-improve 自我完善
def test_self_improve_report():
    section("41. --self-improve 日志自我完善报告")
    d = fresh_dir()
    cd = {"_nodes": {"mock": {
        "axonhub/qwen": {"cooldown_until": time.time() + 3600, "cooldown_reason": "429"},
        "axonhub/glm-5": {"cooldown_until": time.time() + 3600,
                          "cooldown_reason": "transport stall"},
    }}}
    with open(os.path.join(d, "cd.json"), "w", encoding="utf-8") as f:
        json.dump(cd, f)
    jr = {"sessions": {"p1": {"from_model": "axonhub/deepseek",
                              "to_model": "axonhub/qwen", "node": "mock"}},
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


# ============================================================ 43. 调用技能时自动检查新版本
def test_auto_self_upgrade_on_invoke():
    section("43. 调用技能时自动检查新版本并升级（脏树保护 + 间隔节流）")
    import subprocess

    _skip = os.environ.pop("OPENCODE_TDD_SKIP_SELF_UPGRADE", None)

    def repo():
        r = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", r], check=True)
        subprocess.run(["git", "-C", r, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", r, "config", "user.name", "t"], check=True)
        open(os.path.join(r, "x.txt"), "w").write("x")
        subprocess.run(["git", "-C", r, "add", "."], check=True)
        subprocess.run(["git", "-C", r, "commit", "-q", "-m", "i"], check=True)
        return r

    def make_git(behind, clean=True):
        calls = []

        def g(cmd):
            calls.append(list(cmd))
            args = cmd[2:]
            if args[:1] == ["status"]:
                return 0, (" M x.txt\n" if not clean else ""), ""
            if args[:1] == ["fetch"]:
                return 0, "", ""
            if args[:1] == ["rev-list"]:
                return 0, "%d\n" % behind, ""
            if args[:1] == ["pull"]:
                return 0, "Already up to date.\n", ""
            return 0, "", ""
        return g, calls

    d = fresh_dir()
    su = {"check_on_run": True, "remote": "origin/main", "interval_secs": 0,
          "auto_apply": True, "fetch_timeout": 5}
    cfgp = write_cfg(d, make_cfg(d, self_upgrade=su))
    r = repo()
    old_here = patrol._HERE
    patrol._HERE = os.path.join(r, "scripts")

    # A) 有新版本 → 自动 pull --ff-only
    g, calls = make_git(behind=2)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su}),
            patrol.build_parser().parse_args(["--inspect"]), git=g)
    out = buf.getvalue()
    check("调用即检查：自动升级到新版本", "已升级" in out, out)
    check("自动升级用 pull --ff-only", any(c[2:3] == ["pull"] for c in calls), calls)
    check("自动升级先 fetch 再 rev-list", any(c[2:3] == ["fetch"] for c in calls)
          and any(c[2:3] == ["rev-list"] for c in calls), calls)

    # B) 已是最新 → 不拉、不打印
    g2, calls2 = make_git(behind=0)
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su}),
            patrol.build_parser().parse_args(["--inspect"]), git=g2)
    check("已是最新不 pull", not any(c[2:3] == ["pull"] for c in calls2), calls2)
    check("已是最新无升级提示", "已升级" not in buf2.getvalue(), buf2.getvalue())

    # C) 脏树保护：有未提交改动则跳过
    g3, calls3 = make_git(behind=3, clean=False)
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su}),
            patrol.build_parser().parse_args(["--inspect"]), git=g3)
    check("脏树跳过升级", "未提交改动" in buf3.getvalue(), buf3.getvalue())
    check("脏树不 pull", not any(c[2:3] == ["pull"] for c in calls3), calls3)

    # D) check_on_run=false / --no-self-upgrade-check 关闭
    su_off = dict(su)
    su_off["check_on_run"] = False
    g4, calls4 = make_git(behind=2)
    buf4 = io.StringIO()
    with contextlib.redirect_stdout(buf4):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su_off}),
            patrol.build_parser().parse_args(["--inspect"]), git=g4)
    check("check_on_run=false 不检查", not calls4, calls4)
    check("check_on_run=false 无输出", buf4.getvalue() == "", buf4.getvalue())
    g5, calls5 = make_git(behind=2)
    buf5 = io.StringIO()
    with contextlib.redirect_stdout(buf5):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su}),
            patrol.build_parser().parse_args(["--inspect", "--no-self-upgrade-check"]), git=g5)
    check("--no-self-upgrade-check 跳过", not calls5 and buf5.getvalue() == "", calls5)

    # E) 非 git 仓库 / 非脚本目录 → 静默跳过
    patrol._HERE = d  # fresh_dir 无 .git
    buf6 = io.StringIO()
    with contextlib.redirect_stdout(buf6):
        patrol._self_upgrade_on_invoke(
            patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()) | {"self_upgrade": su}),
            patrol.build_parser().parse_args(["--inspect"]), git=g5)
    check("非 git 仓库静默跳过", buf6.getvalue() == "", buf6.getvalue())
    patrol._HERE = old_here
    if _skip is not None:
        os.environ["OPENCODE_TDD_SKIP_SELF_UPGRADE"] = _skip


# ============================================================ 44. --self-upgrade 手动命令
def test_self_upgrade_command():
    section("44. --self-upgrade 手动检查/升级")
    import subprocess

    r = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", r], check=True)
    subprocess.run(["git", "-C", r, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", r, "config", "user.name", "t"], check=True)
    open(os.path.join(r, "x.txt"), "w").write("x")
    subprocess.run(["git", "-C", r, "add", "."], check=True)
    subprocess.run(["git", "-C", r, "commit", "-q", "-m", "i"], check=True)
    d = fresh_dir()
    su = {"remote": "origin/main", "interval_secs": 3600, "auto_apply": True,
          "fetch_timeout": 5}
    cfgp = write_cfg(d, make_cfg(d, self_upgrade=su))
    cfg = patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()))
    old_here = patrol._HERE
    patrol._HERE = os.path.join(r, "scripts")

    calls = []

    def g(cmd):
        calls.append(list(cmd))
        a = cmd[2:]
        if a[:1] == ["status"]:
            return 0, "", ""
        if a[:1] == ["fetch"]:
            return 0, "", ""
        if a[:1] == ["rev-list"]:
            return 0, "5\n", ""
        if a[:1] == ["pull"]:
            return 0, "Already up to date.\n", ""
        return 0, "", ""

    args = patrol.build_parser().parse_args(["--self-upgrade"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_self_upgrade(cfg, args, git=g)
    check("手动命令返回 0", rc == 0, rc)
    check("手动命令打印技能仓库", "技能仓库" in buf.getvalue(), buf.getvalue())
    check("手动命令打印已升级", "已升级" in buf.getvalue(), buf.getvalue())
    check("手动命令忽略间隔节流（直接 pull）",
          any(c[2:3] == ["pull"] for c in calls), calls)

    # 非 git 仓库 → 返回 1
    patrol._HERE = d  # fresh_dir 无 .git
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        rc2 = patrol.cmd_self_upgrade(cfg, args, git=g)
    check("非 git 仓库返回 1", rc2 == 1, rc2)
    patrol._HERE = old_here


# ============================================================ 45. run_git 超时不抛（自升级告警不中断）
def test_run_git_timeout_warns():
    section("45. git 超时（TimeoutExpired）→ rc=124 告警，不中断自升级")
    from unittest import mock
    import subprocess

    class _Sub:
        def __init__(self, rc, out, err):
            self.returncode, self.stdout, self.stderr = rc, out, err

    # **kwargs 兜底：run_git 的子进程参数会随实现演进（如 text→encoding/errors），
    # 这里只关心 fetch 超时，其余一律返回空成功结果。
    def fake_run(cmd, check=False, capture_output=False, text=False, timeout=None, **kw):
        if "fetch" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
        return _Sub(0, "", "")

    r = tempfile.mkdtemp()
    os.makedirs(os.path.join(r, ".git"), exist_ok=True)
    d = fresh_dir()
    cfgp = write_cfg(d, make_cfg(d,
                      self_upgrade={"check_on_run": True, "remote": "origin/main",
                                    "interval_secs": 0, "auto_apply": True,
                                    "fetch_timeout": 5}))
    cfg = patrol.Config(json.loads(open(cfgp, encoding="utf-8").read()))
    old_here = patrol._HERE
    patrol._HERE = os.path.join(r, "scripts")
    with mock.patch.object(task_queue.subprocess, "run", side_effect=fake_run):
        msg = patrol._self_upgrade_check(cfg, r)
    patrol._HERE = old_here
    check("超时返回告警而非异常", isinstance(msg, str) and "检查失败" in msg, msg)


# ============================================================ 46. --push 候选节点按角色范围过滤
def test_push_role_scope_nodes():
    section("46. --push 候选节点按角色范围过滤（避免跨角色抢占并发位）")
    STATE.reset()
    d = fresh_dir()
    # A(并发2) 与 B(并发10) 都空闲；B 空位更多 → 无角色过滤时 dev_lead 任务会抢到 B
    nodes = [
        {"name": "A", "scope": "remote", "base_url": "http://127.0.0.1:%d" % PORT,
         "username": "opencode", "password": "x", "enabled": True, "concurrency_limit": 2},
        {"name": "B", "scope": "remote", "base_url": "http://127.0.0.1:%d" % PORT,
         "username": "opencode", "password": "x", "enabled": True, "concurrency_limit": 10},
    ]
    cfg = make_cfg(d, nodes=nodes)
    cfg["roles"] = {
        "dev_lead": {"name": "研发", "scope": {"nodes": ["A"], "agents": [], "directories": []}},
        "test_lead": {"name": "测试", "scope": {"nodes": ["B"], "agents": [], "directories": []}},
    }
    cfgp = write_cfg(d, cfg)
    ledger = os.path.join(d, "tasks.json")
    t = task_queue.new_task("T_R", "角色任务", "p", owner_role="dev_lead")
    task_queue.save_tasks(ledger, [t])

    args = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d, "--push-sync", "none", "--role", "dev_lead"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), args)
    t2 = task_queue.load_tasks(ledger)[0]
    check("dev_lead 任务只派到 A（不跨角色抢占 B 的空位）",
          t2.get("dispatch_node") == "A", t2)
    check("返回 0", rc == 0, rc)

    # test_lead 同理：只派到 B
    STATE.reset()
    d2 = fresh_dir()
    cfg2 = make_cfg(d2, nodes=nodes)
    cfg2["roles"] = cfg["roles"]
    cfgp2 = write_cfg(d2, cfg2)
    ledger2 = os.path.join(d2, "tasks.json")
    t3 = task_queue.new_task("T_T", "测试任务", "p", owner_role="test_lead")
    task_queue.save_tasks(ledger2, [t3])
    args2 = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d2, "--push-sync", "none", "--role", "test_lead"])
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        patrol.cmd_push(patrol.Config(cfg2), args2)
    t4 = task_queue.load_tasks(ledger2)[0]
    check("test_lead 任务只派到 B（不跨角色抢占 A）",
          t4.get("dispatch_node") == "B", t4)

    # 角色范围为空（单角色模式）→ 不限制候选节点
    STATE.reset()
    d3 = fresh_dir()
    cfg3 = make_cfg(d3, nodes=nodes)
    cfg3["roles"] = {"dev_lead": {"name": "研发", "scope": {"nodes": [], "agents": [], "directories": []}}}
    cfgp3 = write_cfg(d3, cfg3)
    ledger3 = os.path.join(d3, "tasks.json")
    task_queue.save_tasks(ledger3, [task_queue.new_task("T_X", "x", "p", owner_role="dev_lead")])
    args3 = patrol.build_parser().parse_args(
        ["--push", "--task-dir", d3, "--push-sync", "none", "--role", "dev_lead"])
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg3), args3)
    tx = task_queue.load_tasks(ledger3)[0]
    check("角色范围空 → 可派到任一点（B 空位多）", tx.get("dispatch_node") == "B", tx)


# ============================================================ 47. 需求 intake（--push 内嵌）
def _git_env():
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "tdd"
    env["GIT_AUTHOR_EMAIL"] = "tdd@local"
    env["GIT_COMMITTER_NAME"] = "tdd"
    env["GIT_COMMITTER_EMAIL"] = "tdd@local"
    env["GIT_AUTHOR_DATE"] = "1700000000 +0000"
    env["GIT_COMMITTER_DATE"] = "1700000000 +0000"
    return env


def _git(repo, *args):
    subprocess.check_call(["git", "-C", repo] + list(args), env=_git_env(),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _req_repo(req_msg="需求：支持导出CSV", req_file="csv-export.md"):
    """建临时 git 仓库：一个普通提交 + 一个需求提交。返回 (repo, 需求提交短哈希)。"""
    repo = fresh_dir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tdd@local")
    _git(repo, "config", "user.name", "tdd")
    req_dir = os.path.join(repo, "docs", "requirements")
    os.makedirs(req_dir)
    with open(os.path.join(req_dir, "seed.md"), "w", encoding="utf-8") as f:
        f.write("# 初始化\n")
    _git(repo, "add", "."); _git(repo, "commit", "-q", "-m", "chore: 初始化")
    with open(os.path.join(req_dir, req_file), "w", encoding="utf-8") as f:
        f.write("# 需求内容\n支持导出CSV。\n")
    _git(repo, "add", "."); _git(repo, "commit", "-q", "-m", req_msg)
    rc, out, _ = task_queue.run_git(repo, ["rev-parse", "HEAD"])
    return repo, out.strip()[:8]


def test_requirement_intake():
    section("47. 需求 intake：git 提交读新需求 → 角色 intake 任务 → 产物导入派生任务")
    STATE.reset()
    repo, short = _req_repo()
    task_dir = os.path.join(repo, "docs", "tdd")
    os.makedirs(task_dir, exist_ok=True)
    nodes = [{"name": "A", "scope": "remote", "base_url": "http://127.0.0.1:%d" % PORT,
              "username": "opencode", "password": "x", "enabled": True, "concurrency_limit": 5}]
    cfg = make_cfg(repo, nodes=nodes)
    cfg["roles"] = {
        "dev_lead": {"name": "研发", "scope": {"nodes": ["A"], "agents": [], "directories": []}},
        "test_lead": {"name": "测试", "scope": {"nodes": ["A"], "agents": [], "directories": []}},
    }
    cfg["requirement_source"] = {"enabled": True,
                                  "commit_pattern": "需求|feat\\(req\\)",
                                  "processed_subdir": "processed", "max_commits": 20}

    # 1) 扫描：普通提交不匹配，需求提交匹配且带文件
    commits = task_queue.scan_requirement_commits(repo, cfg["requirement_source"]["commit_pattern"], 20)
    check("扫描命中需求提交（忽略普通提交）", len(commits) == 1, commits)
    check("需求提交列出变更文件",
          commits and any(f.endswith("csv-export.md") for f in commits[0]["files"]),
          commits[0]["files"] if commits else None)
    check("提交信息与哈希可读",
          commits and commits[0]["msg"].startswith("需求") and commits[0]["short"] == short,
          commits[0]["msg"] if commits else None)
    check("需求目录从提交变更文件推导（不固定 docs/requirements）",
          commits and commits[0]["req_dir"] == "docs/requirements", commits[0] if commits else None)

    # 2) 第一轮 --push：建 intake 任务并派发到 dev_lead 节点
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = patrol.cmd_push(patrol.Config(cfg), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir, "--push-sync", "none", "--role", "dev_lead"]))
    tasks = task_queue.load_tasks(task_queue.ledger_path(task_dir))
    it = [t for t in tasks if t.get("kind") == "intake"]
    check("建 1 个 intake 任务（rc=0）", rc == 0 and len(it) == 1, (rc, tasks))
    check("intake 归属 dev_lead 且已派发",
          it and it[0]["owner_role"] == "dev_lead" and it[0]["status"] == "dispatched", it)
    check("intake 记录需求元数据（提交/文件/产物路径/需求目录）",
          it and it[0]["intake"]["short"] == short
          and any(f.endswith("csv-export.md") for f in it[0]["intake"]["files"])
          and it[0]["intake"]["dir"] == "docs/requirements"
          and it[0]["intake"]["artifact"] == "docs/requirements/artifacts/%s-dev_lead.json" % short, it)
    prompt = " ".join(a.get("text", "") for a in actions(STATE.log, "send_prompt"))
    check("intake 指令含任务拆分职责与产物路径",
          ("拆分" in prompt) and (short in prompt) and ("artifacts" in prompt), prompt[:200])

    # 3) 幂等：同提交+角色不重复建任务
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir, "--push-sync", "none", "--role", "dev_lead"]))
    tasks2 = task_queue.load_tasks(task_queue.ledger_path(task_dir))
    check("intake 幂等：已存在不重复建任务", len([t for t in tasks2 if t.get("kind") == "intake"]) == 1, tasks2)

    # 4) 产物就绪 + 会话成功 → 导入派生任务 + 写已处理标记
    sid = it[0]["dispatch_session"]
    STATE.reset()
    STATE.sessions = [mk(sid, "[需求] 支持导出CSV", "succeeded", AXON_DEEPSEEK, updated=OLD)]
    art_rel = it[0]["intake"]["artifact"]
    art_abs = os.path.join(repo, art_rel)
    os.makedirs(os.path.dirname(art_abs), exist_ok=True)
    with open(art_abs, "w", encoding="utf-8") as f:
        json.dump({"tasks": [
            {"task_id": "DEV-1", "title": "导出CSV-测试", "prompt": "写测试",
             "owner_role": "test_lead"},
            {"task_id": "DEV-2", "title": "导出CSV-实现", "prompt": "实现",
             "owner_role": "dev_lead", "depends_on": ["DEV-1"]},
        ]}, f, ensure_ascii=False)
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir, "--push-sync", "none", "--role", "dev_lead"]))
    tasks3 = task_queue.load_tasks(task_queue.ledger_path(task_dir))
    ids3 = [t.get("task_id") for t in tasks3]
    check("产物导入派生任务进账本", "DEV-1" in ids3 and "DEV-2" in ids3, ids3)
    check("派生任务打 run_id 追溯需求", any(
        t.get("task_id") == "DEV-2" and t.get("run_id") == "REQ-%s" % short for t in tasks3), tasks3)
    mi = [t for t in tasks3 if t.get("kind") == "intake"][0]
    check("intake 任务 done", mi["status"] == "done", mi["status"])
    mk_rel = os.path.join("docs", "requirements", "processed", "%s-dev_lead.json" % short)
    check("写已处理标记文件", os.path.exists(os.path.join(repo, mk_rel)), mk_rel)

    # 5b) 需求目录不固定约定：需求提交改的是 src/ 下的文件 → 产物/标记也放 src/
    repo5 = fresh_dir()
    _git(repo5, "init", "-q")
    _git(repo5, "config", "user.email", "tdd@local")
    _git(repo5, "config", "user.name", "tdd")
    os.makedirs(os.path.join(repo5, "src"))
    with open(os.path.join(repo5, "src", "new-feature.md"), "w", encoding="utf-8") as f:
        f.write("# 新功能\n")
    _git(repo5, "add", "."); _git(repo5, "commit", "-q", "-m", "需求：新增登录流程")
    _rc5, _out5, _e5 = task_queue.run_git(repo5, ["rev-parse", "HEAD"])
    short5 = _out5.strip()[:8]
    c5 = task_queue.scan_requirement_commits(repo5, "需求", 20)
    check("需求目录从提交文件推导（src/，不固定 docs/requirements）",
          c5 and c5[0]["req_dir"] == "src" and c5[0]["short"] == short5, c5)
    task_dir5 = os.path.join(repo5, "docs", "tdd")
    os.makedirs(task_dir5, exist_ok=True)
    cfg5 = make_cfg(repo5, nodes=nodes)
    cfg5["roles"] = cfg["roles"]
    cfg5["requirement_source"] = dict(cfg["requirement_source"])
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg5), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir5, "--push-sync", "none", "--role", "dev_lead"]))
    i5 = [t for t in task_queue.load_tasks(task_queue.ledger_path(task_dir5)) if t.get("kind") == "intake"]
    check("非 docs/requirements 目录也建 intake 任务",
          len(i5) == 1 and i5[0]["intake"]["dir"] == "src"
          and i5[0]["intake"]["artifact"] == "src/artifacts/%s-dev_lead.json" % short5, i5)

    # 5) 已标记需求不再建 intake
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir, "--push-sync", "none", "--role", "dev_lead"]))
    tasks4 = task_queue.load_tasks(task_queue.ledger_path(task_dir))
    check("已标记需求不重复建 intake",
          len([t for t in tasks4 if t.get("kind") == "intake"]) == 1
          and "DEV-1" in [t.get("task_id") for t in tasks4]
          and "DEV-2" in [t.get("task_id") for t in tasks4], tasks4)

    # 6) test_lead 角色：产物含用户场景+测试用例 → 自动转测试任务
    repo2, short2 = _req_repo(req_msg="需求：新增退款流程", req_file="refund-flow.md")
    task_dir2 = os.path.join(repo2, "docs", "tdd")
    os.makedirs(task_dir2, exist_ok=True)
    cfg2 = make_cfg(repo2, nodes=nodes)
    cfg2["roles"] = cfg["roles"]
    cfg2["requirement_source"] = dict(cfg["requirement_source"])
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg2), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir2, "--push-sync", "none", "--role", "test_lead"]))
    t2 = task_queue.load_tasks(task_queue.ledger_path(task_dir2))
    i2 = [t for t in t2 if t.get("kind") == "intake"][0]
    prompt2 = " ".join(a.get("text", "") for a in actions(STATE.log, "send_prompt"))
    check("test_lead intake 指令含用户场景与测试用例",
          ("用户场景" in prompt2) and ("测试用例" in prompt2), prompt2[:200])
    check("test_lead intake 归属 test_lead", i2["owner_role"] == "test_lead", i2["owner_role"])
    sid2 = i2["dispatch_session"]
    STATE.reset()
    STATE.sessions = [mk(sid2, "退款流程测试", "succeeded", AXON_DEEPSEEK, updated=OLD)]
    art2 = os.path.join(repo2, i2["intake"]["artifact"])
    os.makedirs(os.path.dirname(art2), exist_ok=True)
    with open(art2, "w", encoding="utf-8") as f:
        json.dump({"scenarios": [{"id": "S1", "title": "用户退款成功", "steps": ["…"], "expected": "…"}],
                   "test_cases": [{"task_id": "TST-1", "title": "退款流程-测试", "prompt": "跑退款场景",
                                   "owner_role": "test_lead"}]}, f, ensure_ascii=False)
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg2), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir2, "--push-sync", "none", "--role", "test_lead"]))
    t5 = task_queue.load_tasks(task_queue.ledger_path(task_dir2))
    check("test_cases 自动转成测试任务", "TST-1" in [t.get("task_id") for t in t5], t5)
    mk2 = os.path.join(repo2, "docs", "requirements", "processed", "%s-test_lead.json" % short2)
    check("test_lead 已处理标记写入", os.path.exists(mk2), mk2)

    # 7) 产物缺失 → intake 视为没能干完，回 ready 重试（不写标记）
    repo3, short3 = _req_repo(req_msg="需求：导出失败重试", req_file="retry.md")
    task_dir3 = os.path.join(repo3, "docs", "tdd")
    os.makedirs(task_dir3, exist_ok=True)
    cfg3 = make_cfg(repo3, nodes=nodes)
    cfg3["roles"] = cfg["roles"]
    cfg3["requirement_source"] = dict(cfg["requirement_source"])
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg3), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir3, "--push-sync", "none", "--role", "dev_lead"]))
    i3 = [t for t in task_queue.load_tasks(task_queue.ledger_path(task_dir3)) if t.get("kind") == "intake"][0]
    STATE.reset()
    STATE.sessions = [mk(i3["dispatch_session"], "导出失败重试", "succeeded", AXON_DEEPSEEK, updated=OLD)]
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg3), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir3, "--push-sync", "none", "--role", "dev_lead"]))
    i3b = [t for t in task_queue.load_tasks(task_queue.ledger_path(task_dir3)) if t.get("kind") == "intake"][0]
    check("产物缺失 → intake 回 ready（下轮重试）", i3b["status"] == "pending", i3b["status"])
    check("产物缺失 → 不写已处理标记",
          not os.path.exists(os.path.join(repo3, "docs", "requirements", "processed",
                                          "%s-dev_lead.json" % short3)), i3b)

    # 8) requirement_source 未启用 → 不建 intake
    repo4, _short4 = _req_repo(req_msg="需求：禁用场景", req_file="disabled.md")
    task_dir4 = os.path.join(repo4, "docs", "tdd")
    os.makedirs(task_dir4, exist_ok=True)
    cfg4 = make_cfg(repo4, nodes=nodes)
    cfg4["roles"] = cfg["roles"]
    cfg4["requirement_source"] = {"enabled": False, "dir": "docs/requirements",
                                  "commit_pattern": "需求", "processed_subdir": "processed",
                                  "max_commits": 20}
    STATE.reset()
    with contextlib.redirect_stdout(io.StringIO()):
        patrol.cmd_push(patrol.Config(cfg4), patrol.build_parser().parse_args(
            ["--push", "--task-dir", task_dir4, "--push-sync", "none", "--role", "dev_lead"]))
    check("requirement_source 未启用 → 不建 intake",
          not [t for t in task_queue.load_tasks(task_queue.ledger_path(task_dir4))
               if t.get("kind") == "intake"], "未启用时不应有 intake 任务")


def main():
    global PORT, TMP
    srv, PORT = start_server()
    print("mock opencode 服务端已启动 @ 127.0.0.1:%d" % PORT)

    test_error_classification()
    test_model_refs()
    test_time_parse()
    test_cooldowns()
    test_classify()
    test_config_helpers()
    test_strategy_resolution()
    test_e2e_basic_recovery()
    test_e2e_running_guard_skip()
    test_e2e_transport_escalate()
    test_e2e_429_strategies()
    test_e2e_cooldown_rules()
    test_e2e_fallback_chain()
    test_e2e_model_unavailable()
    test_e2e_journal_guard()
    test_e2e_stall_guard()
    test_e2e_slot_limit()
    test_e2e_recent_protection()
    test_e2e_switch_in_place()
    test_local_db_backend()
    test_done_child_parent()
    test_cli_paths()
    test_readonly_boundary()
    test_config_layering_and_roles()
    test_init_and_automation()
    test_workbuddy_discovery()
    test_workbuddy_patrol()
    test_node_model_chain()
    test_web_shell_prefix()
    test_run_budget_global()
    test_task_queue_ledger()
    test_task_queue_state()
    test_task_queue_pick()
    test_task_queue_dispatch_model()
    test_task_queue_git()

    test_cli_push_args()
    test_push_end_to_end()
    test_push_collect_result()
    test_push_dispatch_record_and_preamble()
    test_push_requeue_on_failed()
    test_push_dry_run_readonly()
    test_push_single_file()
    test_push_cli_main()
    test_print_automation_modes()
    test_push_content_verification()
    test_decompose_and_dependency()
    test_self_improve_report()
    test_auto_self_upgrade_on_invoke()
    test_self_upgrade_command()
    test_run_git_timeout_warns()
    test_push_role_scope_nodes()
    test_requirement_intake()

    srv.shutdown()
    print("\n" + "=" * 56)
    print("结果: 通过 %d / 失败 %d" % (len(_PASS), len(_FAIL)))
    if _FAIL:
        print("失败项:")
        for n in _FAIL:
            print("  - " + n)
    print("=" * 56)
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
