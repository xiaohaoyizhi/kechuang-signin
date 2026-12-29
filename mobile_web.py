# -*- coding: utf-8 -*-
"""手机 H5 教师端：随签到服务器启动，复用教师账号与同一套业务数据。"""
import json
import secrets
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import applog
import teachers


class MobileHub:
    SESSION_TTL = 1800

    def __init__(self, signin_server):
        self.signin = signin_server
        self.sessions = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._cleaner = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._cleaner.start()

    def login(self, payload):
        username = str(payload.get("username", "")).strip()
        if not teachers.verify(username, payload.get("password", "")):
            return {"ok": False, "msg": "账号或密码错误"}
        token = secrets.token_urlsafe(32)
        with self._lock:
            self.sessions[token] = {"username": username,
                                    "last_seen": time.time()}
        return {"ok": True, "token": token, "username": username,
                "data": self.signin.get_all_data()}

    def session(self, token):
        with self._lock:
            sess = self.sessions.get(token)
            if sess is not None:
                sess["last_seen"] = time.time()
            return sess

    def logout(self, token):
        with self._lock:
            self.sessions.pop(token, None)

    def close_all(self):
        self._stop.set()
        with self._lock:
            self.sessions.clear()

    def _cleanup_loop(self):
        while not self._stop.wait(5.0):
            now = time.time()
            with self._lock:
                expired = [t for t, s in self.sessions.items()
                           if now - s["last_seen"] > self.SESSION_TTL]
                for token in expired:
                    self.sessions.pop(token, None)

    def state(self, sess):
        settings = self.signin.settings
        today_type = self.signin._day_type(
            datetime.now().date(), settings.get("holidays", []),
            settings.get("workdays", []))
        return {"ok": True, "username": sess["username"],
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "today_day_type": today_type,
                "data": self.signin.get_all_data()}

    def action(self, sess, path, payload):
        svr = self.signin
        if path == "state":
            return self.state(sess)
        if path == "save_student":
            return svr.save_student(payload.get("student_id"),
                                    payload.get("name", ""),
                                    payload.get("password"))
        if path == "delete_student":
            return svr.delete_student(payload.get("student_id"))
        if path == "undo_roster":
            return svr.undo_roster()
        if path == "checkin_delete":
            return svr.delete_checkins(payload.get("records") or [])
        if path == "leave_review":
            return svr.review_leave(payload.get("leave_id"),
                                    payload.get("status", ""))
        if path == "leave_delete":
            return svr.delete_leave(payload.get("leave_id"))
        if path == "project_review":
            return svr.review_project(
                payload.get("student_id"), payload.get("time"),
                payload.get("status", "已评审"), payload.get("comment", ""))
        if path == "project_delete":
            return svr.delete_projects(payload.get("records") or [])
        if path == "spotcheck_now":
            return svr.request_spotcheck(payload.get("student_id"))
        if path == "kick":
            return svr.kick_student(payload.get("student_id"))
        if path == "announce":
            return svr.announce(payload.get("text", ""))
        if path == "private_msg":
            return svr.send_private_message(
                payload.get("student_id"), payload.get("text", ""),
                sess["username"])
        if path == "save_settings":
            return svr.save_settings(
                payload.get("arrive_by"), payload.get("leave_after"),
                face_liveness=payload.get("face_liveness"),
                face_spotcheck=payload.get("face_spotcheck"),
                spotcheck_min_minutes=payload.get("spotcheck_min_minutes"),
                spotcheck_max_minutes=payload.get("spotcheck_max_minutes"))
        if path == "password":
            return teachers.set_password(
                sess["username"], payload.get("old_password", ""),
                payload.get("new_password", ""))
        return {"ok": False, "msg": "未知操作"}


class MobileRequestHandler(BaseHTTPRequestHandler):
    server_version = "SigninTeacherMobile/1.0"

    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path, content_type):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            self._send_json({"ok": False, "msg": "页面不存在"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _token(self):
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.startswith("Bearer ") else ""

    def _payload(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > 2 * 1024 * 1024:
                return None
            return json.loads(self.rfile.read(size).decode("utf-8"))
        except Exception:
            return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_file(config.resource_path("mobile.html"),
                            "text/html; charset=utf-8")
            return
        if path == "/app.ico":
            self._send_file(config.resource_path("app.ico"), "image/x-icon")
            return
        if path == "/manifest.json":
            self._send_json({
                "name": "科创生签到系统教师端", "short_name": "教师签到管理",
                "start_url": "/", "display": "standalone",
                "background_color": "#f4f7fb", "theme_color": "#2563eb",
                "icons": [{"src": "/app.ico", "sizes": "256x256",
                           "type": "image/x-icon"}]})
            return
        self._send_json({"ok": False, "msg": "接口不存在"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        payload = self._payload()
        if payload is None:
            self._send_json({"ok": False, "msg": "请求数据格式错误"}, 400)
            return
        if path == "/api/login":
            self._send_json(self.server.hub.login(payload))
            return
        token = self._token()
        if path == "/api/logout":
            self.server.hub.logout(token)
            self._send_json({"ok": True, "msg": "已退出"})
            return
        sess = self.server.hub.session(token)
        if sess is None:
            self._send_json({"ok": False, "msg": "登录已失效，请重新登录"}, 401)
            return
        if not path.startswith("/api/"):
            self._send_json({"ok": False, "msg": "接口不存在"}, 404)
            return
        try:
            self._send_json(self.server.hub.action(sess, path[5:], payload))
        except Exception as e:
            applog.error("手机教师端操作失败 path=%s error=%s" % (path, e))
            self._send_json({"ok": False, "msg": "操作失败，请稍后重试"}, 500)

    def log_message(self, fmt, *args):
        pass


class MobileWebServer:
    def __init__(self, signin_server, port=config.MOBILE_WEB_PORT):
        self.signin = signin_server
        self.port = port
        self.hub = MobileHub(signin_server)
        self._httpd = None
        self._thread = None

    def start(self):
        candidates = [self.port]
        for p in config.MOBILE_WEB_PORT_CANDIDATES:
            if p not in candidates:
                candidates.append(p)
        for port in candidates:
            try:
                httpd = ThreadingHTTPServer(("0.0.0.0", port),
                                            MobileRequestHandler)
            except OSError:
                continue
            httpd.daemon_threads = True
            httpd.hub = self.hub
            self._httpd = httpd
            self.port = port
            self._thread = threading.Thread(target=httpd.serve_forever,
                                            daemon=True)
            self._thread.start()
            applog.info("手机 H5 教师端已启动 port=%d" % port)
            return True
        applog.warn("手机 H5 教师端启动失败：没有可用端口")
        return False

    def is_running(self):
        return self._httpd is not None

    def stop(self):
        self.hub.close_all()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        self._thread = None
