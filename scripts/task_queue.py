#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
task_queue.py — 主节点→工作节点任务分发（--push）的账本读写与 git 同步助手。

零第三方依赖（仅标准库 json/os/subprocess），**不 import patrol.py**（避免循环依赖）。

公共接口（均为纯函数 / 可注入 git，便于测试与复用）：
  · ledger_path / new_task / load_tasks / save_tasks        — 任务账本（tasks.json）读写
  · transition / pending_for / dispatched_for               — 任务状态机与查询
  · free_slots / pick_node                                  — 并发槽位与节点选择
  · find_repo_root / run_git / git_pull / git_commit / git_sync — git 同步

状态机（合法转移，其余抛 ValueError）：
  pending → dispatched → done
  pending → failed（派发前取消）
  dispatched → failed
"""

import json
import os
import subprocess

DEFAULT_TASK_DIR = "docs/tdd"

# 合法状态转移表。
_ALLOWED_TRANSITIONS = {
    "pending": {"dispatched", "failed"},
    "dispatched": {"done", "failed"},
}

# git_sync 缺省提交信息。
_SYNC_COMMIT_MSG = "同步任务账本"


# ============================================================ 账本路径
def ledger_path(task_dir):
    """账本文件路径：<task_dir>/tasks.json。"""
    return os.path.join(task_dir, "tasks.json")


# ============================================================ 任务构造
def new_task(task_id, title, prompt, workdir=None, agent=None, model=None,
             stage=None, owner_role=None):
    """新建任务 dict，默认 status="pending"，其余字段为空/None。"""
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
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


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


def run_git(repo, args, git="git"):
    """在 repo 目录执行 git 命令，返回 (rc, stdout, stderr)。

    git 为字符串：subprocess.run([git, "-C", repo] + args, check=False, capture_output=True, text=True)。
    git 为 callable：调用 git(["-C", repo] + args) 并归一化结果。
    """
    cmd = ["-C", repo] + list(args)
    if callable(git):
        return _normalize_result(git(cmd))
    proc = subprocess.run([git] + cmd, check=False, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def git_pull(repo, git="git"):
    """git pull --rebase。"""
    return run_git(repo, ["pull", "--rebase"], git=git)


def git_commit(repo, msg, git="git"):
    """git add tasks.json 后 git commit -m msg。"""
    add_rc, add_out, add_err = run_git(repo, ["add", "tasks.json"], git=git)
    if add_rc != 0:
        return add_rc, add_out, add_err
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
