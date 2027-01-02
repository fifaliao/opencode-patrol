#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
local_db.py — 本机 opencode 会话的零依赖只读巡检（SQLite，仅标准库）。

opencode 的本地状态存储在 ``~/.local/share/opencode/opencode.db``（SQLite）。
本模块把 `session_v2` / `session_message` 表读成与 HTTP ``list_sessions`` 条目
同构的 dict，使巡检逻辑（patrol.py）对「本地 SQLite」与「远端 HTTP」两后端
完全一致：

    session dict 形态：
      {id, title, directory, model, parent_id, outcome,
       time: {updated, idle, busy}, location: {directory}}

运行判定（与 opencode_client._is_running_detail 同语义）：
    time.busy > time.idle  → 正在运行（v2 无 status 字段）。

错误与上下文读取（同 HTTP 消息体直读语义）：
    session_error_text(sid) —— 取该会话最后一条带 error 的消息（``<type>: <message>``）
    last_user_text(sid)     —— 取最后一条真实 user 消息文本（任务上下文，供续做指令）
    message_count(sid)      —— 消息数（原地恢复防卡死守卫用）

【portability】零第三方依赖；只读打开（mode=ro），不写 DB、不创建文件。
"""

import json
import os
import sqlite3

# 终态 outcome（与 patrol.py / opencode_client.py 同口径）
TERMINAL_OUTCOMES = ("succeeded", "failed", "interrupted", "completed", "canceled", "error")


def _expand(path):
    return os.path.abspath(os.path.expanduser(path or ""))


class LocalDBError(Exception):
    pass


class LocalDB:
    """只读封装 opencode 本地 SQLite。"""

    def __init__(self, db_path):
        self.path = _expand(db_path)
        if not os.path.exists(self.path):
            raise LocalDBError("本地 DB 不存在: %s" % self.path)
        try:
            uri = "file:%s?mode=ro" % self.path.replace("\\", "/")
            self._con = sqlite3.connect(uri, uri=True)
            self._con.execute("PRAGMA query_only=ON")
        except sqlite3.Error as e:
            raise LocalDBError("打开本地 DB 失败: %s" % e)

    def close(self):
        try:
            self._con.close()
        except Exception:
            pass

    # ---------- 会话枚举 ----------
    def list_sessions(self, limit=1000, since_ms=0, order="desc"):
        """列出会话（时间倒序）。返回与 HTTP list_sessions 同构的 dict 列表。

        since_ms>0 时只返回 time_updated 晚于该值的会话（限时巡检）。
        """
        q = ("SELECT id, parent_id, title, directory, path, model, agent,"
             "       idle_outcome, time_updated, time_idle, time_busy"
             " FROM session_v2")
        params = []
        if since_ms:
            q += " WHERE time_updated IS NOT NULL AND time_updated > ?"
            params.append(int(since_ms))
        q += " ORDER BY time_updated DESC"
        if limit:
            q += " LIMIT ?"
            params.append(int(limit))
        try:
            rows = self._con.execute(q, params).fetchall()
        except sqlite3.Error as e:
            raise LocalDBError("枚举本地会话失败: %s" % e)
        out = []
        for r in rows:
            (sid, parent, title, directory, path, model, agent,
             idle_outcome, t_updated, t_idle, t_busy) = r
            model_d = self._parse_model(model)
            upd = self._ms(t_updated)
            idle = self._ms(t_idle)
            busy = self._ms(t_busy)
            outcome = (idle_outcome or "").lower()
            out.append({
                "id": sid,
                "parent_id": parent,
                "title": title or "",
                "directory": directory or path or "",
                "path": path or "",
                "model": model_d,
                "agent": agent or "",
                "outcome": outcome,
                "time": {"updated": upd, "idle": idle, "busy": busy},
                "location": {"directory": directory or path or ""},
                "_local": True,
            })
        return out

    @staticmethod
    def _parse_model(model):
        if model is None:
            return None
        if isinstance(model, dict):
            return model
        try:
            d = json.loads(model) if isinstance(model, str) else {}
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    @staticmethod
    def _ms(v):
        try:
            return int(v) if v is not None else 0
        except Exception:
            return 0

    # ---------- 消息直读 ----------
    def _tail_messages(self, sid, limit=400):
        """取该会话最近 limit 条消息（时间倒序→正序），只读 data 列。"""
        try:
            rows = self._con.execute(
                "SELECT type, data FROM session_message"
                " WHERE session_id=? ORDER BY time_created DESC LIMIT ?",
                (sid, int(limit))).fetchall()
        except sqlite3.Error:
            return []
        msgs = []
        for mtype, data in rows:
            try:
                d = json.loads(data) if data else {}
            except Exception:
                d = {}
            if isinstance(d, dict):
                msgs.append({"type": mtype, "data": d})
        msgs.reverse()  # 时间正序（旧→新）
        return msgs

    def session_error_text(self, sid):
        """该会话最后一条真实错误文本 ``<type>: <message>``（无则 ""）。"""
        last = None
        for m in self._tail_messages(sid):
            err = m["data"].get("error")
            if isinstance(err, dict) and err:
                last = err
        if not last:
            return ""
        etype = str(last.get("type") or "")
        emsg = str(last.get("message") or "")
        return ("%s: %s" % (etype, emsg)).strip(": ").strip()

    def last_user_text(self, sid, cap=4000):
        """最后一条真实 user 消息文本（任务上下文）；无则 ""。"""
        for m in self._tail_messages(sid):
            if str(m.get("type") or "") != "user":
                continue
            d = m["data"]
            txt = str(d.get("text") or "").strip()
            if txt:
                return txt[:cap]
        return ""

    def message_count(self, sid):
        try:
            return int(self._con.execute(
                "SELECT count(*) FROM session_message WHERE session_id=?", (sid,)).fetchone()[0])
        except Exception:
            return 0

    def done_child_parent_ids(self, done_outcomes=("succeeded", "completed")):
        """返回「存在已完成子会话」的父会话 id 集合。

        基于会话树（DB 事实）而非 journal：某会话 P 若有一个子会话 C（C.parent_id==P.id）
        且 C 的 outcome 属于 done_outcomes，则 P 的实际任务已由 C 完成，P 无需恢复。
        供 patrol 判定「已由其派生子会话完成」——不受 --force / --reset-journal 影响。
        """
        try:
            rows = self._con.execute(
                "SELECT parent_id, idle_outcome FROM session_v2"
                " WHERE parent_id IS NOT NULL AND parent_id != ''"
            ).fetchall()
        except sqlite3.Error:
            return set()
        done = set(done_outcomes)
        out = set()
        for parent, idle_outcome in rows:
            if parent and str(idle_outcome or "").lower() in done:
                out.add(parent)
        return out

    def unstick_stale_session(self, sid):
        """清理卡死的会话执行状态（仅当 time_suspended 非空且 run 实际已不运行）。

        场景：上一轮中断时留下未收尾的 assistant 消息，同时 time_suspended 未被释放，
        导致新 prompt 只进 session_inbox 显示“待发送”而永不执行。
        做法：删除最后一条未完成 assistant 消息及其 parts；清空该会话收件箱；
        清除 time_suspended / time_busy / doorbell / resume_attempts / idle_outcome。
        返回 True 表示做了清理。
        """
        con = None
        try:
            con = sqlite3.connect(self.path, timeout=10)
            row = con.execute(
                "SELECT time_suspended FROM session_v2 WHERE id=?", (sid,)).fetchone()
            if not row or row[0] is None:
                return False
            last = con.execute(
                "SELECT id, data FROM session_message WHERE session_id=? AND type='assistant'"
                " ORDER BY seq DESC LIMIT 1", (sid,)).fetchone()
            if last and '"completed"' not in (last[1] or ""):
                con.execute("DELETE FROM session_part WHERE message_id=?", (last[0],))
                con.execute("DELETE FROM part WHERE message_id=?", (last[0],))
                con.execute("DELETE FROM session_message WHERE id=?", (last[0],))
            con.execute("DELETE FROM session_inbox WHERE session_id=?", (sid,))
            now_ms = int(__import__("time").time() * 1000)
            con.execute(
                "UPDATE session_v2 SET time_suspended=NULL, time_busy=NULL, resume_attempts=0,"
                " doorbell=0, time_idle=?, idle_outcome=NULL WHERE id=?", (now_ms, sid))
            con.commit()
            return True
        except sqlite3.Error:
            return False
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass

    def health(self):
        return {"reachable": True, "version": "local-sqlite", "db": self.path}


# ---------- 便捷工厂 ----------
def open_local(db_path):
    return LocalDB(db_path)
