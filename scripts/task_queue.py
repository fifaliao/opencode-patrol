#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
task_queue.py — 主节点→工作节点任务分发（--push）的账本读写与 git 同步助手。

零第三方依赖（仅标准库 json/os/subprocess），**不 import patrol.py**（避免循环依赖）。

公共接口（均为纯函数 / 可注入 git，便于测试与复用）：
  · ledger_path / new_task / load_tasks / save_tasks        — 任务账本（tasks.json）读写
  · transition / pending_for / dispatched_for               — 任务状态机与查询
  · new_dispatch / current_dispatch / find_dispatch / ensure_dispatch — 派发记录（Orca Dispatch）
  · record_worker_done / is_done / is_failed / requeue      — 终局报告（恰好一次）与熔断重排队
  · ledger_active_count                                     — 账本侧活跃派发计数（并发位）
  · set_note / gate_create / gate_resolve                   — 进度备注 / 决策门（跨角色接力）
  · free_slots / pick_node                                  — 并发槽位与节点选择
  · find_repo_root / run_git / git_pull / git_commit / git_sync — git 同步

状态机（合法转移，其余抛 ValueError）：
  pending → dispatched → done
  pending → failed（派发前取消）
  dispatched → failed
  dispatched → pending（瞬态失败回 ready，熔断未到）
  failed → pending（熔断未到，重排队）
  pending/ dispatched → blocked（决策门挂起）
  blocked → pending / dispatched（决策门已决议）

借鉴 Orca（Stably AI 多 Agent 编排）的 Run/Task/Dispatch 模型：
  · 任务（Task）与派发（Dispatch）分离——一个任务可有多次派发尝试，
    每次派发独立记录（dispatch_id / 会话 / 节点 / 状态 / worker_done）。
  · worker_done 恰好一次：按 dispatch_id 幂等，stale 重试无法关闭错误的派发。
  · succeeded 与 failed 语义分离：failed = 没能干完（可重试）；succeeded =
    干完了即使结果不佳（问题写进 summary）。
"""

import json
import os
import re
import subprocess

DEFAULT_TASK_DIR = "docs/tdd"

# 终态 / 活跃态集合。
TERMINAL_STATUSES = ("done", "failed")
LIVE_STATUSES = ("pending", "dispatched", "blocked")

# 合法状态转移表。
_ALLOWED_TRANSITIONS = {
    "pending": {"dispatched", "failed", "blocked"},
    "dispatched": {"done", "failed", "pending", "blocked"},
    "failed": {"pending"},
    "blocked": {"pending", "dispatched"},
}

# 单次派发状态集合（worker_done 之外的活跃派发）。
_DISPATCH_ACTIVE = "active"

# git_sync 缺省提交信息。
_SYNC_COMMIT_MSG = "同步任务账本"


# ============================================================ 账本路径
def ledger_path(task_dir):
    """账本文件路径：<task_dir>/tasks.json。"""
    return os.path.join(task_dir, "tasks.json")


# ============================================================ 任务构造
def new_task(task_id, title, prompt, workdir=None, agent=None, model=None,
             stage=None, owner_role=None):
    """新建任务 dict，默认 status="pending"，其余字段为空/None。

    追加字段（Orca 派发模型）：dispatches（每次派发尝试）、worker_done（终局报告，
    恰好一次）、attempts（已派发次数）、dispatch_seq（自增序号）、gate（决策门）、
    note（无唤醒进度备注）、last_error（最近一次派发/收结果错误）。
    """
    return {
        "task_id": task_id,
        "title": title,
        "prompt": prompt,
        "workdir": workdir,
        "agent": agent,
        "model": model,
        "stage": stage,
        "owner_role": owner_role,
        "status": "pending",
        "dispatches": [],
        "worker_done": None,
        "attempts": 0,
        "dispatch_seq": 0,
        "gate": None,
        "note": None,
        "note_at": None,
        "last_error": None,
    }


# ============================================================ 账本读写
def load_tasks(path):
    """读取账本。缺失 / 损坏 / 非 list 一律返回 []。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return data


def save_tasks(path, tasks):
    """原子写账本：tmp + '.' + pid → os.replace；UTF-8、ensure_ascii=False、indent=2。"""
    _atomic_write_json(path, tasks)


def _atomic_write_json(path, obj):
    """原子写 JSON：tmp + '.' + pid → os.replace；UTF-8、ensure_ascii=False、indent=2。

    save_tasks（账本）与 write_intake_marker（已处理标记）共用，保证同一写盘语义。
    """
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, os.path.basename(path) + ".tmp." + str(os.getpid()))
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, os.path.abspath(path))


# ============================================================ 状态机与查询
def transition(task, new_status, **fields):
    """校验并执行状态转移；非法抛 ValueError；合法则原地改 status 并 update(**fields)。"""
    cur = task.get("status")
    if new_status not in _ALLOWED_TRANSITIONS.get(cur, set()):
        raise ValueError("非法状态转移: %r -> %r" % (cur, new_status))
    task["status"] = new_status
    task.update(**fields)
    return task


def pending_for(tasks, role=None):
    """status=="pending" 且（role 为空或 owner_role==role）的任务列表。"""
    out = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if t.get("status") != "pending":
            continue
        if role and t.get("owner_role") != role:
            continue
        out.append(t)
    return out


def dispatched_for(tasks):
    """status=="dispatched" 的任务列表。"""
    return [t for t in tasks if isinstance(t, dict) and t.get("status") == "dispatched"]


def ready_tasks(tasks):
    """就绪任务 = status=="pending" 且依赖（depends_on）全部 done。

    用于 --push 的可选依赖门控（push_dependency_gating=true）：只有依赖
    全部完成的任务才进入派发候选，实现任务拆解后的拓扑排序。
    """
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


# ============================================================ 派发记录（Orca Dispatch）
def dispatch_id(task_id, seq):
    """派发记录 id：`<task_id>#<seq>`（可读、稳定，便于人工在 git 账本里核对）。"""
    return "%s#%d" % (task_id, seq)


def new_dispatch(task, node, session_id, now_ms=None):
    """登记一次派发尝试：追加 dispatches 记录，自增 dispatch_seq / attempts。

    同时把「当前派发」写到任务顶层（dispatch_node / dispatch_session /
    dispatched_at），兼容旧格式账本与 `--push` 收结果路径。返回该派发记录。
    """
    seq = int(task.get("dispatch_seq") or 0) + 1
    task["dispatch_seq"] = seq
    task["attempts"] = int(task.get("attempts") or 0) + 1
    rec = {
        "dispatch_id": dispatch_id(task.get("task_id") or "", seq),
        "task_id": task.get("task_id"),
        "node": node,
        "session_id": session_id,
        "attempt": seq,
        "status": _DISPATCH_ACTIVE,
        "worker_done": None,
        "created_at": now_ms,
    }
    task.setdefault("dispatches", []).append(rec)
    task["dispatch_node"] = node
    task["dispatch_session"] = session_id
    task["dispatched_at"] = now_ms
    return rec


def current_dispatch(task):
    """最近一次派发记录；无则返回 None。"""
    ds = task.get("dispatches") or []
    return ds[-1] if ds else None


def find_dispatch(task, dispatch_id_value):
    """按 dispatch_id 查派发记录；dispatch_id_value 为空时回退最近一次。"""
    ds = task.get("dispatches") or []
    if dispatch_id_value:
        for d in ds:
            if isinstance(d, dict) and d.get("dispatch_id") == dispatch_id_value:
                return d
        return None
    return current_dispatch(task)


def ensure_dispatch(task, now_ms=None):
    """为旧格式账本补登派发记录（有顶层派发字段但无 dispatches 时）。"""
    if current_dispatch(task) is not None:
        return current_dispatch(task)
    sid = task.get("dispatch_session")
    node = task.get("dispatch_node")
    if not sid:
        return None
    return new_dispatch(task, node, sid, now_ms=task.get("dispatched_at") or now_ms)


# ============================================================ 终局报告（worker_done 恰好一次）
def record_worker_done(task, dispatch_id_value, outcome, summary=None,
                       files_modified=None, now_ms=None):
    """按 dispatch_id 幂等地记录终局报告；已记录则返回 False（stale 重试不再覆盖）。

    outcome 语义（借 Orca）：
      succeeded/completed → 任务干完了（结果不佳也写进 summary），任务 done；
      failed           → 没能干完（如拿不到仓库），任务 failed，可重排队。
    任务状态必须为 dispatched 才会落定；已是终态视为「别人先落了」→ False。
    """
    rec = find_dispatch(task, dispatch_id_value)
    if rec is None:
        rec = ensure_dispatch(task, now_ms=now_ms)
    if rec is None:
        return False
    if rec.get("worker_done") is not None:
        return False                      # 已落定：恰好一次
    if task.get("status") != "dispatched":
        return False                      # 别人先落定了

    wd = {
        "dispatch_id": rec.get("dispatch_id"),
        "task_id": task.get("task_id"),
        "outcome": outcome,
        "summary": summary,
        "files_modified": files_modified or [],
        "at": now_ms,
    }
    rec["worker_done"] = wd
    rec["status"] = "done" if outcome in ("succeeded", "completed") else "failed"

    new_status = "done" if outcome in ("succeeded", "completed") else "failed"
    transition(task, new_status, finished_at=now_ms, worker_done=wd)
    task["last_error"] = None if new_status == "done" else summary
    return True


def is_done(task):
    return task.get("status") == "done"


def is_failed(task):
    return task.get("status") == "failed"


def requeue(task, reason=None, now_ms=None):
    """熔断未到：失败回 ready（failed → pending），保留 attempts 供熔断计数。"""
    fields = {"requeued_at": now_ms}
    if reason is not None:
        fields["last_error"] = reason
    transition(task, "pending", **fields)
    return task


# ============================================================ 并发位：账本侧活跃派发
def ledger_active_count(tasks, node_name):
    """账本里在该节点上「仍活跃」的派发数：status=active 且尚未 worker_done。

    只计每任务最近一次派发；已落定（worker_done）的派发不再占位——否则
    已完成的 worker 会话仍占着并发位，会让「最空节点」算错。
    """
    n = 0
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        cur = current_dispatch(t)
        if cur is None or not node_name or cur.get("node") != node_name:
            continue
        if cur.get("status") == _DISPATCH_ACTIVE and not cur.get("worker_done"):
            n += 1
    return n


# ============================================================ 进度备注（无唤醒上报）
def set_note(task, text, now_ms=None):
    """写无唤醒进度备注（≤500 字符，超长截断）。返回最终写入的字符串。"""
    s = "" if text is None else str(text)
    if len(s) > 500:
        s = s[:497] + "..."
    task["note"] = s
    task["note_at"] = now_ms
    return s


# ============================================================ 决策门（跨角色接力）
def gate_create(task, question, options=None, by=None, now_ms=None):
    """为任务建一个决策门（coordinator 拥有的问题），并把任务挂起为 blocked。"""
    gate = {
        "question": question,
        "options": list(options or []),
        "resolution": None,
        "resolved_by": None,
        "resolved_at": None,
        "created_by": by,
        "created_at": now_ms,
    }
    task["gate"] = gate
    if task.get("status") in ("pending", "dispatched"):
        transition(task, "blocked",
                   blocked_reason=("等待决策门: %s" % str(question))[:200])
    return gate


def gate_resolve(task, resolution, by=None, now_ms=None):
    """决议决策门：首个决议生效；同值重放幂等；冲突返回 False（answer_conflict）。"""
    gate = task.get("gate")
    if not isinstance(gate, dict):
        raise ValueError("任务未建决策门: %r" % (task.get("task_id"),))
    if gate.get("resolution") is None:
        gate["resolution"] = resolution
        gate["resolved_by"] = by
        gate["resolved_at"] = now_ms
        task["blocked_reason"] = None
        return True
    return gate.get("resolution") == resolution


# ============================================================ 并发槽位与节点选择
def free_slots(running, concurrency):
    """剩余槽位：max(0, concurrency - running)。"""
    return max(0, concurrency - running)


def pick_node(nodes, running_map):
    """按 free_slots 降序选节点，返回 (node_name, slots)；全满返回 None。

    nodes 为 [{name, concurrency_limit}]（concurrency_limit 缺省 1）；
    running_map 为 {node_name: 正在运行的任务数}（缺省按 0 计）。
    """
    best = None
    for node in nodes or []:
        if isinstance(node, dict):
            name = node.get("name")
            concurrency = node.get("concurrency_limit", 1)
        else:
            name = node
            concurrency = 1
        if not name:
            continue
        running = running_map.get(name, 0) if isinstance(running_map, dict) else 0
        slots = free_slots(running or 0, concurrency)
        if slots > 0 and (best is None or slots > best[1]):
            best = (name, slots)
    return best


# ============================================================ git 同步
def find_repo_root(task_dir):
    """从 task_dir 逐级向上找含 .git（文件或目录）的目录；找不到返回 task_dir 本身。"""
    d = os.path.abspath(task_dir)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(task_dir)
        d = parent


def _normalize_result(result):
    """把 callable git 的返回值归一化为 (rc, stdout, stderr)。

    接受 (rc, stdout, stderr) 元组/list、带 returncode/.stdout/.stderr 的对象，或裸 int。
    """
    if hasattr(result, "returncode"):
        return (result.returncode,
                getattr(result, "stdout", "") or "",
                getattr(result, "stderr", "") or "")
    if isinstance(result, (tuple, list)) and len(result) >= 3:
        return result[0], result[1] or "", result[2] or ""
    if isinstance(result, int):
        return result, "", ""
    raise TypeError("_normalize_result: 无法识别的返回值类型 %r" % type(result).__name__)


def run_git(repo, args, git="git", timeout=None):
    """在 repo 目录执行 git 命令，返回 (rc, stdout, stderr)。

    git 为字符串：subprocess.run([git, "-C", repo] + args, check=False,
    capture_output=True, text=True, timeout=timeout)；超时返回 rc=124（不抛）。
    git 为 callable：调用 git(["-C", repo] + args) 并归一化结果（忽略 timeout）。
    """
    cmd = ["-C", repo] + list(args)
    if callable(git):
        return _normalize_result(git(cmd))
    try:
        # 固定 UTF-8 解码：git 输出（中文提交信息/路径）在 Windows 默认按 locale（GBK）
        # 解码会 UnicodeDecodeError，扫描需求提交会静默返回空。errors="replace" 兜底，
        # 避免单次不可解码字节毁掉整轮。
        proc = subprocess.run([git] + cmd, check=False, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as e:
        return 124, "", "git timeout: %s" % (e or "")


def git_pull(repo, git="git"):
    """git pull --rebase。"""
    return run_git(repo, ["pull", "--rebase"], git=git)


def git_commit(repo, msg, git="git", paths=None):
    """git add <paths>（默认 ["tasks.json"]）后 git commit -m msg。"""
    for p in (paths or ["tasks.json"]):
        rc, out, err = run_git(repo, ["add", p], git=git)
        if rc != 0:
            return rc, out, err
    return run_git(repo, ["commit", "-m", msg], git=git)


def git_sync(repo, mode, git="git"):
    """按模式同步：none 不动 / pull / commit / both（先 pull 后 commit）。"""
    if mode == "none":
        return 0, "", ""
    if mode == "pull":
        return git_pull(repo, git=git)
    if mode == "commit":
        return git_commit(repo, _SYNC_COMMIT_MSG, git=git)
    if mode == "both":
        pull_res = git_pull(repo, git=git)
        if pull_res[0] != 0:
            return pull_res
        return git_commit(repo, _SYNC_COMMIT_MSG, git=git)
    raise ValueError("未知 git_sync 模式: %r（应为 none/pull/commit/both）" % (mode,))


# ============================================================ 需求 intake（git 提交源）
def _derive_req_dir(files):
    """从需求提交变更的文件推导需求目录：取第一个变更文件所在目录。

    不固定 docs/requirements 之类的目录约定——需求内容 = 该提交变更的文件，
    产物/已处理标记就放在这些文件所在的目录（<dir>/artifacts/、<dir>/processed/）。
    无变更文件时返回空串（产物/标记落到仓库根）。
    """
    for f in (files or []):
        f = (f or "").strip().replace("\\", "/")
        if not f or f.endswith("/"):
            continue
        d = os.path.dirname(f)
        if d:
            return d
    return ""


def scan_requirement_commits(repo, pattern="需求", max_commits=50, git="git"):
    """扫描 git 提交历史，返回需求变更提交（新→旧）：[{commit, short, msg, files, req_dir}]。

    判定：提交信息（subject）匹配 pattern（re.search；pattern 非法时退化为子串
    匹配）。files 为该提交变更的文件相对路径（git show --name-only）；req_dir 为
    从 files 推导的需求目录（产物/已处理标记放这里）。无 .git / git 失败 → []。
    """
    try:
        n = max(1, int(max_commits or 50))
    except Exception:
        n = 50
    rc, out, _err = run_git(repo, ["log", "-n", str(n), "--format=%H%x1f%s%x1e"], git=git)
    if rc != 0:
        return []
    rows = []
    for chunk in (out or "").split("\x1e"):
        chunk = (chunk or "").strip("\n").strip()
        if not chunk:
            continue
        parts = chunk.split("\x1f")
        commit = (parts[0] or "").strip()
        msg = (parts[1] if len(parts) > 1 else "").strip()
        if not commit:
            continue
        matched = True
        if pattern:
            try:
                matched = bool(re.search(pattern, msg))
            except re.error:
                matched = (pattern in msg)
        if not matched:
            continue
        files = []
        rc2, out2, _e2 = run_git(repo, ["-c", "core.quotepath=off", "show",
                                        "--name-only", "--format=", commit], git=git)
        if rc2 == 0:
            files = [ln.strip() for ln in (out2 or "").splitlines() if ln.strip()]
        rows.append({"commit": commit, "short": commit[:8], "msg": msg,
                     "files": files, "req_dir": _derive_req_dir(files)})
    return rows


def intake_marker_rel_path(req_dir, processed_subdir, commit_short, role):
    """已处理标记文件相对路径：<req_dir>/<processed_subdir>/<short>-<role>.json（正斜杠）。"""
    return "%s/%s/%s-%s.json" % (str(req_dir).strip("/"),
                                 (processed_subdir or "processed").strip("/"),
                                 commit_short, role)


def read_intake_markers(repo, req_dir, processed_subdir="processed"):
    """读已处理标记，返回 {(commit_short, role): marker_dict}；缺失/损坏忽略该文件。"""
    sub = (processed_subdir or "processed").strip("/")
    d = os.path.join(repo, str(req_dir).strip("/"), sub)
    out = {}
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:
            continue
        if isinstance(m, dict) and m.get("short") and m.get("role"):
            out[(str(m["short"]), str(m["role"]))] = m
    return out


def write_intake_marker(repo, req_dir, processed_subdir, marker, git="git"):
    """写一个已处理标记（原子写），并 git add 该文件（提交由 --push 统一做）。返回相对路径。"""
    rel = intake_marker_rel_path(req_dir, processed_subdir, marker.get("short"), marker.get("role"))
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _atomic_write_json(path, marker)
    try:
        run_git(repo, ["add", rel], git=git)
    except Exception:
        pass
    return rel
