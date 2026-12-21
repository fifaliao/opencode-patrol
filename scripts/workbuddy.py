# -*- coding: utf-8 -*-
"""workbuddy 任务账本发现与 opencode 会话关联（零依赖，只读）。

【定位】opencode-patrol 的巡检对象除了 opencode 节点上的会话，还包括
**workbuddy 任务账本**（tdd-orchestrator 系列的 `<项目>/.workbuddy/tasks.json`）。
账本里每条任务带 `session`（opencode 会话 id）——据此把任务与 opencode 会话关联，
从而在巡检/恢复时知道「这个中断的会话属于哪个任务（tdd_key / 阶段 / 项目）」。

【发现方式（自动，无需逐项目配置）】
1. 会话目录反查：opencode 会话自带 `location.directory`，从该目录向上最多 N 级
   查找 `<dir>/.workbuddy/tasks.json`（默认 N=2）——真实项目会自动命中。
2. 显式扫描根：配置 `workbuddy.discover_roots` 下的目录树（限深度、限数量）。

【只读纪律】只读 tasks.json / .tdd/config.json，绝不写账本、不派发任务；
恢复仍由 patrol 通过 opencode API 对会话发续做指令完成。
"""

import json
import os

# 扫描时跳过的重目录（避免把扫描拖死）
_SKIP_DIRS = {
    "node_modules", ".git", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".next", ".turbo", ".cache", ".idea", ".vscode",
    "dist", "build", "target", "tmp", ".tmp", "logs", ".gradle", ".m2",
}

# 任务状态：这些视为「已收口」，其会话不再恢复（避免噪音）
INACTIVE_TASK_STATUSES = {
    "done", "superseded", "canceled", "cancelled", "archived", "closed", "merged",
}

DEFAULT_WORKBUDDY_DIR = ".workbuddy"


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def project_meta(project_dir):
    """读取项目元信息：`.tdd/config.json` 的 workbuddy_dir / repo_root / project_name。

    缺 `.tdd/config.json` 时按约定 `<项目>/.workbuddy` 处理。
    """
    project_dir = os.path.abspath(project_dir)
    tdd = _read_json(os.path.join(project_dir, ".tdd", "config.json")) or {}
    repo_root = tdd.get("repo_root") or project_dir
    wdir = tdd.get("workbuddy_dir") or DEFAULT_WORKBUDDY_DIR
    if not os.path.isabs(wdir):
        wdir = os.path.join(repo_root, wdir)
    return {
        "project_dir": project_dir,
        "project": tdd.get("project_name") or os.path.basename(project_dir.rstrip("\\/")),
        "repo_root": repo_root,
        "workbuddy_dir": wdir,
        "workbuddy_dir_raw": tdd.get("workbuddy_dir") or DEFAULT_WORKBUDDY_DIR,
        "tdd_config": os.path.join(project_dir, ".tdd", "config.json"),
    }


def ledger_path(project_dir):
    """项目账本路径；不存在返回 ""。"""
    meta = project_meta(project_dir)
    p = os.path.join(meta["workbuddy_dir"], "tasks.json")
    return p if os.path.isfile(p) else ""


def _candidate_dirs_from_session(session):
    d = ""
    loc = session.get("location")
    if isinstance(loc, dict):
        d = loc.get("directory") or ""
    return d or session.get("directory") or ""


def discover_from_dirs(dirs, up_levels=2):
    """会话目录反查账本：从每个目录向上最多 up_levels 级找 .workbuddy/tasks.json。"""
    found = []
    seen = set()
    for d in dirs:
        if not d:
            continue
        try:
            p = os.path.abspath(os.path.expanduser(str(d)))
        except Exception:
            continue
        for _ in range(max(0, int(up_levels)) + 1):
            lp = ledger_path(p)
            if lp:
                rp = os.path.normcase(os.path.abspath(lp))
                if rp not in seen:
                    seen.add(rp)
                    found.append(lp)
                break
            parent = os.path.dirname(p)
            if not parent or parent == p:
                break
            p = parent
    return found


def discover_ledgers(roots, max_depth=3, max_ledgers=50):
    """在显式根目录下限深扫描 `.workbuddy/tasks.json`（跳过重目录）。"""
    found = []
    seen = set()
    for root in roots or []:
        if not root:
            continue
        try:
            root = os.path.abspath(os.path.expanduser(str(root)))
        except Exception:
            continue
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("\\/").count(os.sep)
        for cur, subdirs, files in os.walk(root):
            depth = cur.rstrip("\\/").count(os.sep) - base_depth
            # 先看当前目录是否为项目根（<cur>/.workbuddy/tasks.json），再决定是否继续下钻
            if ".workbuddy" in subdirs:
                lp = os.path.join(cur, ".workbuddy", "tasks.json")
                if os.path.isfile(lp):
                    rp = os.path.normcase(os.path.abspath(lp))
                    if rp not in seen:
                        seen.add(rp)
                        found.append(lp)
                subdirs[:] = [x for x in subdirs if x != ".workbuddy"]
            if depth >= max(1, int(max_depth)):
                subdirs[:] = []
            else:
                subdirs[:] = [x for x in subdirs if x not in _SKIP_DIRS]
            if len(found) >= int(max_ledgers):
                return found
    return found


def task_is_active(status):
    st = str(status or "").strip().lower()
    return st not in INACTIVE_TASK_STATUSES


def _task_meta(task, meta, ledger):
    sid = task.get("session") or ""
    if not isinstance(sid, str) or not sid.startswith("ses_"):
        sid = ""
    return {
        "task_id": task.get("id") or "",
        "title": task.get("title") or "",
        "tdd_key": task.get("tdd_key") or "",
        "tdd_stage": task.get("tdd_stage") or "",
        "status": str(task.get("status") or "").lower(),
        "active": task_is_active(task.get("status")),
        "label": task.get("label") or "",
        "client": task.get("client") or "",
        # 派发归属：任务被派到了哪个节点实例（tdd-orchestrator 写入账本）
        "dispatch_instance": task.get("dispatch_instance") or "",
        "prev_dispatch_instance": task.get("prev_dispatch_instance") or "",
        "dispatched_at": task.get("dispatched_at") or task.get("dispatch_at") or "",
        "workdir": task.get("workdir") or "",
        "kind": task.get("kind") or "",
        "session": sid,
        "project": meta.get("project") or "",
        "repo_root": meta.get("repo_root") or "",
        "ledger": ledger,
    }


class WorkbuddyIndex:
    """workbuddy 任务索引：账本摘要 + 会话→任务映射。"""

    def __init__(self, ledger_paths=None):
        self.ledger_paths = list(ledger_paths or [])
        self.tasks = []
        self.by_session = {}
        self.ledgers = []
        for lp in self.ledger_paths:
            self._load(lp)

    def _load(self, ledger):
        doc = _read_json(ledger) or {}
        tasks = doc.get("tasks") or []
        if not isinstance(tasks, list):
            return
        meta = project_meta(os.path.dirname(os.path.dirname(ledger)))
        linked = 0
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tm = _task_meta(t, meta, ledger)
            self.tasks.append(tm)
            sid = tm["session"]
            if not sid:
                continue
            linked += 1
            prev = self.by_session.get(sid)
            # 同一会话可能挂多条任务（重派/历史）：优先保留「在飞」的那条
            if prev is None or (not prev.get("active") and tm["active"]):
                self.by_session[sid] = tm
        self.ledgers.append({
            "ledger": ledger,
            "project": meta.get("project"),
            "repo_root": meta.get("repo_root"),
            "workbuddy_dir": meta.get("workbuddy_dir"),
            "tasks": len(tasks),
            "linked_sessions": linked,
        })

    # ---- 查询 ----
    def enabled(self):
        return True

    def task_for(self, sid):
        return self.by_session.get(sid) if sid else None

    def active_tasks(self):
        return [t for t in self.tasks if t.get("active")]

    def linked_session_ids(self):
        return set(self.by_session.keys())

    def unresolved_tasks(self, session_ids):
        """在飞任务里、会话未被巡检枚举到的（可能被 limit 截断或属于其它节点）。"""
        seen = set(session_ids or [])
        return [t for t in self.tasks if t.get("active") and t.get("session") and t["session"] not in seen]

    def summary(self):
        st = {}
        for t in self.tasks:
            st[t.get("status") or "?"] = st.get(t.get("status") or "?", 0) + 1
        return {
            "enabled": True,
            "ledger_count": len(self.ledgers),
            "task_count": len(self.tasks),
            "open_tasks": len(self.active_tasks()),
            "linked_sessions": len(self.by_session),
            "status_counts": st,
            "ledgers": self.ledgers,
        }


def discover(cfg, sessions=None):
    """按配置自动发现 workbuddy 账本并建索引。

    cfg.workbuddy:
      enabled            总开关（默认 true）
      scan_session_dirs  用会话目录反查账本（默认 true）
      session_dir_up_levels 向上级数（默认 2）
      discover_roots     额外显式扫描根目录（默认 []）
      max_depth / max_ledgers 扫描深度与数量上限
    """
    wb = getattr(cfg, "workbuddy", None) or {}
    if not wb.get("enabled", True):
        return WorkbuddyIndex([]), {"enabled": False, "ledger_paths": []}

    paths = []
    if wb.get("scan_session_dirs", True):
        dirs = []
        seen_dirs = set()
        for s in (sessions or []):
            d = _candidate_dirs_from_session(s)
            if d and d not in seen_dirs:
                seen_dirs.add(d)
                dirs.append(d)
        paths += discover_from_dirs(dirs, up_levels=int(wb.get("session_dir_up_levels", 2)))

    roots = wb.get("discover_roots") or []
    if roots:
        paths += discover_ledgers(roots,
                                  max_depth=int(wb.get("max_depth", 3)),
                                  max_ledgers=int(wb.get("max_ledgers", 50)))

    # 去重（保持顺序）
    uniq = []
    seen = set()
    for p in paths:
        rp = os.path.normcase(os.path.abspath(p))
        if rp not in seen:
            seen.add(rp)
            uniq.append(p)

    index = WorkbuddyIndex(uniq)
    info = index.summary()
    info["ledger_paths"] = uniq
    return index, info


def annotate_sessions(sessions, index):
    """给会话对象挂 `workbuddy` 元信息（原地修改）。"""
    if not index:
        return sessions
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        t = index.task_for(s.get("id"))
        if t:
            s["workbuddy"] = t
    return sessions


def wb_line(wb_task):
    """任务元信息的一行描述，用于续做指令/巡检输出。"""
    if not wb_task:
        return ""
    bits = [wb_task.get("task_id") or ""]
    if wb_task.get("tdd_key"):
        bits.append(wb_task.get("tdd_key"))
    if wb_task.get("tdd_stage"):
        bits.append(wb_task.get("tdd_stage"))
    if wb_task.get("project"):
        bits.append("项目 " + str(wb_task.get("project")))
    if wb_task.get("status"):
        bits.append("状态 " + str(wb_task.get("status")))
    dn = dispatch_node(wb_task)
    if dn:
        bits.append("派发节点 " + dn)
    return " · ".join([b for b in bits if b])


def dispatch_node(wb_task):
    """任务派发到的节点实例名（`dispatch_instance`，缺省回退 `client`）。"""
    if not wb_task:
        return ""
    return str(wb_task.get("dispatch_instance") or wb_task.get("client") or "")
