#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
opencode_client.py — opencode HTTP API 的零依赖封装（仅用 Python 标准库）。

依据官方 server 文档（https://opencode.ai/docs/server）：
  opencode 是客户端/服务器架构；`opencode`(TUI / serve) 会在后台起 HTTP 服务器。
  服务器暴露的 API（根路径）：
    GET  /global/health                      -> { healthy, version }
    GET  /session                            -> Session[]
    POST /session            {title?, model?, parentID?, location?} -> Session
    GET  /session/:id                        -> Session
    GET  /session/:id/message                -> [{ info, parts }]
    POST /session/:id/prompt  {text}         -> 入队即返回（异步执行）
    POST /session/:id/abort                  -> boolean
    POST /session/:id/permissions/:pid       -> boolean
    GET  /model                              -> ModelInfo[]
    GET  /agent                              -> Agent[]

认证：HTTP Basic。用户名默认 `opencode`（OPENCODE_SERVER_USERNAME 可改），
      密码 = OPENCODE_SERVER_PASSWORD。

前缀自适应：官方 API 在根路径；个别部署可能挂在 /api 下。
            首次请求自动探测（先 /global/health 再 /api/global/health），
            探测失败回退根路径。注意：Rune web 壳（桌面/网页版）在根路径返回
            HTML 而非 JSON——本封装以「返回体可解析为 JSON」为有效判定，
            避免把 web 壳误判为 API。

【portability】零第三方依赖；所有只读方法默认短超时，保证巡检轮次有界。
"""

import base64
import json
import time
import urllib.parse
import urllib.request
import urllib.error

# 终态 outcome 集合（同 patrol.py 口径）：命中即会话已结束。
_TERMINAL_OUTCOMES = ("succeeded", "failed", "interrupted", "completed", "canceled", "error")


class OpenCodeError(Exception):
    def __init__(self, status, message, url):
        self.status = status
        self.message = message
        self.url = url
        super().__init__(f"[{status}] {url}: {message}")


class OpenCodeClient:
    def __init__(self, base_url, username="opencode", password="", api_version="v2",
                 timeout=60, short_timeout=12, verify_ssl=True, auto_approve=True,
                 default_directory=""):
        self.base_url = base_url.rstrip("/")
        self.username = username or "opencode"
        self.password = password
        self.api_version = api_version
        self.timeout = timeout
        self.short_timeout = short_timeout
        self.auto_approve = auto_approve
        self.default_directory = default_directory or ""
        self._prefix = None            # 自动探测得到："" 或 "/api"
        self._last_resp = {}           # session_id -> 最近一次同步 message 响应
        self._pre_fp = {}              # session_id -> 发送 prompt 前的消息指纹基线
        self._ctx = None
        if not verify_ssl and self.base_url.startswith("https"):
            import ssl
            self._ctx = ssl.create_default_context()
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE

    # ---------- 前缀探测 ----------
    def _ep(self, path, **kw):
        return self.base_url + (self._prefix or "") + path.format(**kw)

    def _detect_prefix(self):
        """探测 API 前缀：优先根路径（官方），其次 /api。短超时保持心跳有界。

        【web 壳防护】探测以「响应体为 JSON 且含预期字段」为有效判据——Rune web 壳
        在根路径返回 HTML（HTTP 200），不视为 API 端点，继续尝试 /api。
        """
        if self._prefix is not None:
            return self._prefix
        for prefix in ("", "/api"):
            try:
                req = urllib.request.Request(self.base_url + prefix + "/global/health",
                                             method="GET", headers=self._auth_header())
                resp = self._open(req, timeout=self.short_timeout)
                code = getattr(resp, "status", 200)
                if code == 200:
                    raw = self._read(resp)
                    if self._looks_json(raw):
                        self._prefix = prefix
                        return self._prefix
            except OpenCodeError as e:
                if e.status == 401:  # 可达但需认证 → 该前缀有效（至少不是 HTML 壳）
                    self._prefix = prefix
                    return self._prefix
            except Exception:
                continue
        # 回退探测：部分部署把 web 壳挂在根路径，只在 /api 下暴露会话 API，
        # 且 /global/health 不存在（404）。此时用只读的 /session 返回 JSON 判定前缀。
        for prefix in ("", "/api"):
            try:
                req = urllib.request.Request(self.base_url + prefix + "/session",
                                             method="GET", headers=self._auth_header())
                resp = self._open(req, timeout=self.short_timeout)
                code = getattr(resp, "status", 200)
                if code == 200 and self._looks_json(self._read(resp)):
                    self._prefix = prefix
                    return self._prefix
            except OpenCodeError as e:
                if e.status == 401:  # 可达但需认证 → 该前缀有效
                    self._prefix = prefix
                    return self._prefix
            except Exception:
                continue
        self._prefix = ""
        return self._prefix

    @staticmethod
    def _looks_json(raw):
        s = raw.decode("utf-8", "replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        return s.startswith("{") or s.startswith("[")

    # ---------- 底层 ----------
    def _auth_header(self):
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        return {"Authorization": "Basic " + token}

    def _open(self, req, timeout=None):
        t = self.timeout if timeout is None else timeout
        try:
            if self._ctx is not None:
                return urllib.request.urlopen(req, timeout=t, context=self._ctx)
            return urllib.request.urlopen(req, timeout=t)
        except urllib.error.HTTPError as e:
            raise OpenCodeError(e.code, e.read().decode("utf-8", "replace")[:500], req.full_url)
        except urllib.error.URLError as e:
            raise OpenCodeError(0, f"连接失败: {e.reason}", req.full_url)

    @staticmethod
    def _read(resp):
        try:
            return resp.read()
        except Exception:
            return b""

    def _request(self, method, path, body=None, as_json=True, timeout=None, **kw):
        self._detect_prefix()
        url = self._ep(path, **kw)
        data = None
        headers = self._auth_header()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        resp = self._open(req, timeout=timeout)
        raw = self._read(resp)
        if not raw:
            return None
        if as_json:
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return raw.decode("utf-8", "replace")
        return raw.decode("utf-8", "replace")

    # ---------- 健康 / 元数据 ----------
    def health(self):
        try:
            return self._request("GET", "/global/health")
        except OpenCodeError as e:
            if e.status in (404, 405):
                try:
                    data = self._request("GET", "/session")
                    n = len(data.get("data") or []) if isinstance(data, dict) else 0
                    return {"reachable": True, "version": "session-api-ok", "sessions": n}
                except OpenCodeError:
                    pass
            raise

    def spec(self):
        return self._request("GET", "/doc", as_json=False)

    def agents(self):
        return self._request("GET", "/agent")

    def available_models(self):
        """该实例真实可用模型引用集合（``providerID/modelID``）；读取失败返回空集合。"""
        try:
            payload = self._request("GET", "/model")
        except Exception:
            return set()
        found = set()

        def walk(node):
            if isinstance(node, dict):
                provider = node.get("providerID")
                ident = node.get("id")
                if isinstance(provider, str) and isinstance(ident, str):
                    found.add("%s/%s" % (provider, node.get("modelID") or ident))
                    found.add("%s/%s" % (provider, ident))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(payload)
        return found

    # ---------- 会话生命周期 ----------
    def list_sessions(self, directory=None, limit=100, offset=0):
        """列会话。显式带 limit（服务端默认只返 50 条）；支持 offset 分页。"""
        path = "/session"
        qs = []
        if limit:
            qs.append("limit=%d" % int(limit))
        if offset:
            qs.append("offset=%d" % int(offset))
        if qs:
            path += "?" + "&".join(qs)
        data = self._request("GET", path)
        if isinstance(data, list):
            return {"data": data}
        if isinstance(data, dict):
            return {"data": data.get("data") or data.get("sessions") or []}
        return {"data": []}

    def create_session(self, title=None, agent=None, model=None, directory=None,
                       permissions=None, session_id=None, parent_id=None, **_kw):
        body = {}
        if parent_id:
            body["parentID"] = parent_id
        if title:
            body["title"] = title
        if agent:
            body["agent"] = agent
        if model:
            body["model"] = model
        if directory or self.default_directory:
            body["location"] = {"directory": directory or self.default_directory}
        if permissions:
            body["permissions"] = permissions
        info = self._request("POST", "/session", body)
        if isinstance(info, dict):
            data = info.get("data") if isinstance(info.get("data"), dict) else info
            sid = data.get("id")
            if sid and permissions and not body.get("permissions"):
                try:
                    self._request("PATCH", "/session/{id}", id=sid,
                                  body={"permissions": permissions})
                except OpenCodeError:
                    pass
        return info

    def get_session(self, session_id):
        return self._request("GET", "/session/{id}", id=session_id, timeout=self.short_timeout)

    def delete_session(self, session_id):
        return self._request("DELETE", "/session/{id}", id=session_id)

    def interrupt(self, session_id):
        return self._request("POST", "/session/{id}/abort", id=session_id, body={})

    def set_session_model(self, session_id, model):
        """切换会话后续调用使用的模型（v2: POST /session/{id}/model）。"""
        body = {"model": {"id": model.get("id"), "providerID": model.get("providerID")}}
        if model.get("variant"):
            body["model"]["variant"] = model.get("variant")
        return self._request("POST", "/session/{id}/model", id=session_id, body=body)

    def session_status(self, session_id=None):
        data = None
        try:
            raw = self._request("GET", "/session/status")
            if isinstance(raw, dict) and not str(raw.get("_tag") or "").startswith("Invalid"):
                data = raw
        except Exception:
            data = None
        if session_id:
            if isinstance(data, dict) and data.get(session_id) is not None:
                return data[session_id]
            try:
                detail = self.get_session(session_id)
                d = (detail.get("data") if isinstance(detail, dict) else None) or detail
                if isinstance(d, dict):
                    return self._synthesize_status(d)
            except Exception:
                return None
            return None
        if isinstance(data, dict):
            return data
        out = {}
        try:
            info = self.list_sessions()
            for s in (info.get("data") or []) if isinstance(info, dict) else []:
                if isinstance(s, dict) and s.get("id"):
                    out[s["id"]] = self._synthesize_status(s)
        except Exception:
            pass
        return out

    def _synthesize_status(self, d):
        d = d if isinstance(d, dict) else {}
        outcome = str(d.get("outcome") or "").lower()
        err = d.get("error")
        running = False
        interrupted = False
        if outcome in _TERMINAL_OUTCOMES or err:
            if outcome == "interrupted":
                status = "interrupted"
                interrupted = True
            elif outcome in ("failed", "error") or err:
                status = "failed"
            elif outcome in ("succeeded", "completed", "canceled"):
                status = "idle"
            else:
                status = "failed"
        else:
            running = self._is_running_detail(d)
            status = "busy" if running else "idle"
        return {"running": running, "interrupted": interrupted, "error": err,
                "outcome": outcome, "status": status, "time": d.get("time") or {}}

    def respond_permission(self, session_id, permission_id, allow=True, remember=True):
        return self._request("POST", "/session/{id}/permissions/{pid}",
                             id=session_id, pid=permission_id,
                             body={"response": "allow" if allow else "deny", "remember": remember})

    # ---------- 消息 / 执行 ----------
    def send_prompt(self, session_id, text, files=None, agents=None, skills=None,
                    resume=True, metadata=None, no_reply=False, system=None):
        try:
            self._pre_fp[session_id] = self._fingerprint(session_id)
        except Exception:
            pass
        body = {"text": text}
        # v2 prompt API: resume=false 只入队不启动；缺省行为不稳定，显式传布尔值
        body["resume"] = bool(resume)
        if files:
            body["files"] = files
        if agents:
            body["agents"] = agents
        if skills:
            body["skills"] = skills
        if metadata:
            body["metadata"] = metadata
        try:
            resp = self._request("POST", "/session/{id}/prompt", id=session_id, body=body)
        except OpenCodeError as e:
            if e.status != 404:
                raise
            v1 = {"parts": [{"type": "text", "text": text}]}
            if system:
                v1["system"] = system
            if no_reply:
                v1["noReply"] = True
            resp = self._request("POST", "/session/{id}/message", id=session_id, body=v1)
        if isinstance(resp, dict):
            self._last_resp[session_id] = resp
        return resp

    def list_messages(self, session_id, limit=50):
        lim = max(1, int(limit or 50))
        path = "/session/{id}/message"
        if lim > 50:
            path += "?limit=%d" % min(lim, 200)
        data = self._request("GET", path, id=session_id, timeout=self.short_timeout)
        msgs = []
        if isinstance(data, list):
            msgs = data
        elif isinstance(data, dict):
            msgs = data.get("data") or data.get("messages") or []
        if len(msgs) >= 2:
            def _t(m):
                t = (m.get("time") or {}).get("created") if isinstance(m, dict) else None
                return t if isinstance(t, (int, float)) else None
            t0, t1 = _t(msgs[0]), _t(msgs[-1])
            if t0 is not None and t1 is not None and t0 > t1:
                msgs = list(reversed(msgs))
        if limit and isinstance(msgs, list):
            msgs = msgs[-limit:]
        return msgs

    # ---------- 结果提取 ----------
    @staticmethod
    def extract_text(message):
        if not message:
            return ""
        if isinstance(message, str):
            return message
        if isinstance(message, dict) and isinstance(message.get("parts"), list):
            info = message.get("info") or {}
            parts = message.get("parts")
        elif isinstance(message, dict) and isinstance(message.get("content"), list):
            info = message
            parts = message.get("content")
        else:
            info = message
            parts = None
        if isinstance(parts, list):
            chunks = []
            for p in parts:
                if isinstance(p, dict):
                    if isinstance(p.get("text"), str) and p.get("text"):
                        chunks.append(p["text"])
                elif isinstance(p, str):
                    chunks.append(p)
            if chunks:
                return "\n".join(chunks)
        for key in ("text", "content", "message"):
            v = info.get(key) if isinstance(info, dict) else None
            if isinstance(v, str) and v:
                return v
            if isinstance(v, list):
                return "\n".join(str(x) for x in v)
        pl = info.get("payload") if isinstance(info, dict) else None
        if isinstance(pl, dict) and isinstance(pl.get("text"), str) and pl["text"]:
            return pl["text"]
        return ""

    def _role_of(self, message):
        if isinstance(message, dict):
            info = message.get("info") if isinstance(message.get("info"), dict) else message
            return str(info.get("role") or info.get("type") or "").lower()
        return ""

    def last_assistant_text(self, session_id=None, messages=None):
        if messages is None:
            messages = self.list_messages(session_id)
        for m in reversed(messages if isinstance(messages, list) else []):
            if self._role_of(m) in ("assistant", "ai", "bot"):
                t = self.extract_text(m)
                if t:
                    return t
        for m in reversed(messages if isinstance(messages, list) else []):
            t = self.extract_text(m)
            if t:
                return t
        return ""

    # ---------- 完成判定 ----------
    @staticmethod
    def _is_busy(status):
        if not isinstance(status, dict):
            return False
        for key in ("running", "busy", "active", "working"):
            if status.get(key) is True:
                return True
        s = str(status.get("status") or status.get("state") or "").lower()
        return s in ("running", "busy", "working", "active", "pending", "thinking")

    @staticmethod
    def _is_running_detail(st):
        if not isinstance(st, dict):
            return False
        outcome = str(st.get("outcome") or "").lower()
        err = st.get("error")
        if outcome in _TERMINAL_OUTCOMES or err:
            return False
        t = st.get("time")
        upd = idle = busy = None
        if isinstance(t, dict):
            upd, idle, busy = t.get("updated"), t.get("idle"), t.get("busy")
        if isinstance(busy, (int, float)):
            if not isinstance(idle, (int, float)) or busy > idle:
                return True
        if isinstance(upd, (int, float)) and isinstance(idle, (int, float)) and upd > idle + 1000:
            return True
        return OpenCodeClient._is_busy(st)

    def wait_for_idle(self, session_id, timeout=600, poll=3, stable_rounds=2):
        resp = self._last_resp.get(session_id)
        if isinstance(resp, dict) and str(resp.get("type") or resp.get("role") or "").lower() in ("assistant", "ai", "bot"):
            out = self.extract_text(resp)
            if out:
                return {"output": out, "timed_out": False, "method": "sync"}
        baseline = self._pre_fp.get(session_id)
        deadline = time.time() + timeout
        last_fp = None
        stable = 0
        while time.time() < deadline:
            try:
                detail = self.get_session(session_id)
                st = detail.get("data") if isinstance(detail, dict) and isinstance(detail.get("data"), dict) else detail
                fp = self._fingerprint(session_id)
                last_role = fp.split("|")[-1].split(":")[0] if fp else ""
                if ((st is None or not self._is_running_detail(st))
                        and (baseline is None or fp != baseline)
                        and last_role in ("assistant", "ai", "bot")):
                    if fp == last_fp:
                        stable += 1
                        if stable >= stable_rounds:
                            return {"output": self.last_assistant_text(session_id),
                                    "timed_out": False, "method": "detail+fingerprint"}
                    else:
                        stable = 0
                    last_fp = fp
                else:
                    stable = 0
                    last_fp = None
            except OpenCodeError:
                pass
            time.sleep(poll)
        return {"output": self.last_assistant_text(session_id), "timed_out": True, "method": "timeout"}

    def _fingerprint(self, session_id, limit=5):
        msgs = self.list_messages(session_id, limit=limit)
        msgs = [m for m in (msgs if isinstance(msgs, list) else [])
                if self._role_of(m) not in ("idle", "system", "")]
        return "|".join(f"{self._role_of(m)}:{len(self.extract_text(m))}"
                        for m in msgs)

    # ---------- 便捷：一次性执行并取结果 ----------
    def run_once(self, text, directory=None, title=None, agent=None, model=None,
                 permissions=None, timeout=600, poll=3):
        info = self.create_session(title=title, agent=agent, model=model,
                                   directory=directory, permissions=permissions)
        sid = info.get("id") if isinstance(info, dict) else None
        if not sid:
            raise OpenCodeError(0, f"创建会话失败: {info}", self._ep("/session"))
        self.send_prompt(sid, text)
        res = self.wait_for_idle(sid, timeout=timeout, poll=poll)
        res["session_id"] = sid
        return res
