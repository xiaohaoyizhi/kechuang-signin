# -*- coding: utf-8 -*-
"""科创生签到系统 - 服务器端
可单独运行：python server.py
也可被教师端嵌入启动/停止。
"""
import os
import sys
import json
import time
import secrets
import random
import threading
import socket
import socketserver
from datetime import datetime, timedelta, date
import calendar

import config
import protocol as proto
import face_engine
import applog
import passwords
import teachers
import backup


# ------------------- 持久化 -------------------
def _load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ------------------- 服务器核心 -------------------
class SigninServer:
    def __init__(self, host=config.SERVER_HOST, port=config.SERVER_PORT):
        self.host = host
        self.port = port
        self._server = None
        self._thread = None
        self._lock = threading.RLock()
        self._udp_sock = None
        self._udp_thread = None
        self.mobile_web = None

        # 学生档案：{student_id: {"name":..., "password": 哈希, "registered":...}}
        self.students = _load_json(config.STUDENTS_FILE, {})
        # 旧数据迁移：补齐默认密码，并把明文密码转换为哈希后落盘
        _migrated = False
        for _info in self.students.values():
            if _info.get("password") in (None, ""):
                _info["password"] = config.DEFAULT_STUDENT_PASSWORD
            if passwords.migrate_student(_info,
                                         config.DEFAULT_STUDENT_PASSWORD):
                _migrated = True
        # 教师账号：首次启动时把 config 中的初始账号哈希写入 数据/teachers.json
        teachers.ensure_accounts()
        # 刷脸登录凭证：{token: {"sid": 学号, "exp": 过期时间戳}}
        self._face_tokens = {}
        # 签到记录：[{student_id, name, type, time}]
        self.checkins = _load_json(config.CHECKINS_FILE, [])
        # 项目上报：[{student_id, name, title, desc, progress, time}]
        self.projects = _load_json(config.PROJECTS_FILE, [])
        # 考勤设置：{"arrive_by": "09:00", "leave_after": "17:00"}
        self.settings = _load_json(config.SETTINGS_FILE, {
            "arrive_by": config.DEFAULT_ARRIVE_BY,
            "leave_after": config.DEFAULT_LEAVE_AFTER})
        self.settings.setdefault("arrive_by", config.DEFAULT_ARRIVE_BY)
        self.settings.setdefault("leave_after", config.DEFAULT_LEAVE_AFTER)
        self.settings.setdefault("face_level", "normal")
        self.settings.setdefault("face_liveness", True)
        self.settings.setdefault("face_spotcheck", True)
        self.settings.setdefault("spotcheck_min_minutes",
                                 config.SPOTCHECK_MIN_MINUTES)
        self.settings.setdefault("spotcheck_max_minutes",
                                 config.SPOTCHECK_MAX_MINUTES)
        self.settings.setdefault("holidays", [])      # 节假日（非上课日）
        self.settings.setdefault("workdays", [])      # 调休上班日（周末上课）
        # 请假记录：[{id, student_id, name, date, reason, status, created}]
        self.leaves = _load_json(config.LEAVES_FILE, [])
        # 离线私信队列：[{student_id, text, from, time}]，学生上线登录后自动送达
        self.offline_messages = _load_json(config.PENDING_MESSAGES_FILE, [])
        # 随机人脸抽查记录与运行状态（只保存结果，不保存抽查照片）
        self.face_checks = _load_json(config.FACE_CHECKS_FILE, [])
        self._face_check_seq = max(
            [int(r.get("id", 0)) for r in self.face_checks] or [0]) + 1
        _stale_checks = False
        for _rec in self.face_checks:
            if _rec.get("status") == "待核验":
                _rec.update(status="未完成", detail="服务器重启，本次抽查中断",
                            completed_at=datetime.now().strftime(
                                "%Y-%m-%d %H:%M:%S"))
                _stale_checks = True
        if _stale_checks:
            _save_json(config.FACE_CHECKS_FILE, self.face_checks)
        self._spotcheck_next = {}       # student_id -> 下次抽查时间戳
        self._spotcheck_pending = {}    # student_id -> 待完成的抽查记录
        self._spotcheck_stop = threading.Event()
        self._spotcheck_thread = None
        self._leave_seq = max([int(l.get("id", 0)) for l in self.leaves] or [0]) + 1
        # 学生档案修改历史：[{time, action, students(修改前的快照)}]，最多保留 20 条
        self.roster_history = _load_json(config.ROSTER_HISTORY_FILE, [])
        # 人脸识别引擎（样本存放在 数据/faces/<学号>/）
        level = self.settings.get("face_level", "normal")
        login_d, verify_d = self.face_distances(level)
        self.face = face_engine.FaceEngine(config.FACE_DIR,
                                           verify_dist=verify_d,
                                           login_dist=login_d)

        # 在线学生：{student_id: {"name", "handler", "addr", "last_seen",
        #   "screen_on":bool, "mode": "full"/"thumb",
        #   "subscribers": {教师handler: set("full"/"thumb")}}}
        self.online = {}
        # 在线教师：{handler: {"name", "last_seen"}}
        self.teachers = {}

        if _migrated:
            # 将迁移后的哈希密码写回磁盘（不再保留明文）
            _save_json(config.STUDENTS_FILE, self.students)
            # 用迁移后的数据刷新当日备份，避免备份中残留明文密码
            try:
                backup.daily_backup(force=True)
            except Exception:
                pass

    # ---------- 生命周期 ----------
    def _port_in_use(self, port=None):
        """预检端口是否已被其它程序占用（避免 Windows 下 SO_REUSEADDR 假启动）"""
        port = port or self.port
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(("127.0.0.1", port))
            return True
        except Exception:
            return False
        finally:
            try:
                probe.close()
            except Exception:
                pass

    def start(self):
        """启动服务器；首选端口被占用时自动依次尝试备选端口"""
        if self._server is not None:
            return False
        # 每天首次启动时自动备份数据（失败不影响启动）
        try:
            backup.daily_backup()
        except Exception:
            pass
        candidates = [self.port]
        for p in config.SERVER_PORT_CANDIDATES:
            if p not in candidates:
                candidates.append(p)
        for port in candidates:
            if self._port_in_use(port):
                continue
            try:
                srv = ThreadingSigninServer((self.host, port),
                                            ClientHandler, server_ref=self)
            except OSError:
                continue
            self._server = srv
            self.port = port
            self._thread = threading.Thread(target=srv.serve_forever,
                                            daemon=True)
            self._thread.start()
            self._start_discovery()
            self._spotcheck_stop.clear()
            self._spotcheck_thread = threading.Thread(
                target=self._spotcheck_loop, daemon=True)
            self._spotcheck_thread.start()
            try:
                from mobile_web import MobileWebServer
                self.mobile_web = MobileWebServer(self)
                self.mobile_web.start()
            except Exception as e:
                applog.warn("手机 H5 学生端启动失败：%s" % e)
            return True
        return False

    # ---------- 局域网自动发现（UDP） ----------
    def _start_discovery(self):
        sock = None
        for port in config.DISCOVERY_PORTS:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("", port))
                s.settimeout(1.0)
                sock = s
                break
            except Exception:
                try:
                    s.close()
                except Exception:
                    pass
        if sock is None:
            return
        self._udp_sock = sock
        self._udp_thread = threading.Thread(target=self._discovery_loop,
                                            daemon=True)
        self._udp_thread.start()

    def _discovery_loop(self):
        magic = config.DISCOVERY_MAGIC.encode("utf-8")
        reply = json.dumps({"service": "signin", "port": self.port}).encode("utf-8")
        while self._udp_sock is not None:
            try:
                data, addr = self._udp_sock.recvfrom(256)
            except socket.timeout:
                continue
            except Exception:
                break
            if data.strip() == magic:
                try:
                    self._udp_sock.sendto(reply, addr)
                except Exception:
                    pass

    def stop(self):
        if self._server is None:
            return False
        self._spotcheck_stop.set()
        if self.mobile_web is not None:
            try:
                self.mobile_web.stop()
            except Exception:
                pass
            self.mobile_web = None
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except Exception:
                pass
            self._udp_sock = None
        # 断开所有连接
        with self._lock:
            for sid, info in list(self.online.items()):
                try:
                    info["handler"].request.close()
                except Exception:
                    pass
            for h in list(self.teachers.keys()):
                try:
                    h.request.close()
                except Exception:
                    pass
        self._server.shutdown()
        self._server.server_close()
        self._server = None
        self._thread = None
        return True

    def is_running(self):
        return self._server is not None

    # ---------- 内部辅助 ----------
    def _save(self):
        _save_json(config.STUDENTS_FILE, self.students)
        _save_json(config.CHECKINS_FILE, self.checkins)
        _save_json(config.PROJECTS_FILE, self.projects)

    def _broadcast_teachers(self, msg):
        with self._lock:
            handlers = list(self.teachers.keys())
        for h in handlers:
            try:
                proto.send_msg(h.request, msg)
            except Exception:
                pass

    def _online_snapshot(self):
        with self._lock:
            return {sid: {"name": info["name"],
                          "addr": info["addr"],
                          "screen_on": info.get("screen_on", False)}
                    for sid, info in self.online.items()}

    def _notify_online(self):
        self._broadcast_teachers({"type": "online_update",
                                  "online": self._online_snapshot()})

    # ---------- 学生上线/下线 ----------
    def student_login(self, handler, student_id, password, addr,
                      face_token=None):
        student_id = str(student_id).strip()
        password = (password or "").strip()
        if not student_id:
            return {"ok": False, "msg": "学号不能为空"}
        with self._lock:
            # 必须由教师端预先录入学生资料，否则禁止登录
            roster = self.students.get(student_id)
            if roster is None:
                return {"ok": False,
                        "msg": "教师端未录入该学号，无法登录\n请联系老师添加学生资料"}
            # 刷脸登录：校验一次性刷脸凭证；否则校验密码
            if face_token:
                rec = self._face_tokens.get(face_token)
                if not rec or rec.get("sid") != student_id \
                        or rec.get("role", "student") != "student" \
                        or rec.get("exp", 0) < time.time():
                    return {"ok": False,
                            "msg": "刷脸凭证已失效，请重新刷脸登录"}
            else:
                if not password:
                    return {"ok": False, "msg": "请输入密码"}
                if not passwords.verify_password(roster.get("password"),
                                                 password):
                    return {"ok": False, "msg": "密码错误，请重新输入"}
            # 以教师录入的姓名为准
            name = roster.get("name", "")
            # 顶号：同学号在其他窗口登录时，通知并断开旧连接
            old = self.online.get(student_id)
            if old:
                try:
                    proto.send_msg(old["handler"].request,
                                   {"type": "kicked",
                                    "msg": "该账号已在另一处登录，本窗口已退出"})
                except Exception:
                    pass
                try:
                    old["handler"].request.close()
                except Exception:
                    pass
            self.online[student_id] = {
                "name": name, "handler": handler, "addr": addr,
                "last_seen": time.time(), "screen_on": False,
                "mode": None, "subscribers": {},
            }
            self._save()
            # 取出该学生的离线留言，登录成功后一并下发
            pending = [dict(m) for m in self.offline_messages
                       if str(m.get("student_id", "")) == student_id]
            if pending:
                self.offline_messages = [
                    m for m in self.offline_messages
                    if str(m.get("student_id", "")) != student_id]
                _save_json(config.PENDING_MESSAGES_FILE,
                           self.offline_messages)
        self._notify_online()
        today_type = self._day_type(datetime.now().date(),
                                    self.settings.get("holidays", []),
                                    self.settings.get("workdays", []))
        return {"ok": True, "msg": "已上线",
                "student_id": student_id, "name": name,
                "settings": dict(self.settings),
                "today_day_type": today_type,
                "has_face": self.face.count(student_id) > 0,
                "today_records": self._today_records(student_id),
                "my_projects": self._my_projects(student_id),
                "pending_messages": pending,
                "my_leaves": [dict(l) for l in self.leaves
                              if l.get("student_id") == student_id]}

    def student_preauth(self, student_id, password):
        """统一登录窗口预校验学号与密码：只做校验，不登记在线、不消费离线留言"""
        student_id = str(student_id or "").strip()
        password = (password or "").strip()
        if not student_id:
            return {"ok": False, "msg": "学号不能为空"}
        with self._lock:
            roster = self.students.get(student_id)
            if roster is None:
                return {"ok": False,
                        "msg": "教师端未录入该学号，无法登录\n请联系老师添加学生资料"}
            if not password:
                return {"ok": False, "msg": "请输入密码"}
            if not passwords.verify_password(roster.get("password"), password):
                return {"ok": False, "msg": "密码错误，请重新输入"}
            return {"ok": True, "msg": "验证通过", "student_id": student_id,
                    "name": roster.get("name", "")}

    def change_password(self, student_id, old_password, new_password):
        """学生自助修改密码（需校验原密码）"""
        student_id = str(student_id).strip()
        new_password = (new_password or "").strip()
        if not student_id or student_id not in self.students:
            return {"ok": False, "msg": "该学号不存在"}
        if len(new_password) < 4:
            return {"ok": False, "msg": "新密码至少 4 位"}
        with self._lock:
            info = self.students[student_id]
            if not passwords.verify_password(info.get("password"),
                                             (old_password or "").strip()):
                return {"ok": False, "msg": "原密码不正确"}
            info["password"] = passwords.hash_password(new_password)
            self._save()
        return {"ok": True, "msg": "密码修改成功，请牢记新密码"}

    def student_logout(self, handler):
        with self._lock:
            for sid, info in list(self.online.items()):
                if info["handler"] is handler:
                    for sub in list(info["subscribers"].keys()):
                        try:
                            proto.send_msg(sub.request,
                                           {"type": "screen_offline",
                                            "student_id": sid})
                        except Exception:
                            pass
                    del self.online[sid]
                    break
        self._notify_online()

    def _today_records(self, student_id):
        today = datetime.now().strftime("%Y-%m-%d")
        return [r for r in self.checkins
                if r.get("student_id") == student_id
                and str(r.get("time", "")).startswith(today)]

    def _my_projects(self, student_id):
        return [dict(p) for p in self.projects
                if p.get("student_id") == student_id]

    # ---------- 签到 ----------
    def do_checkin(self, student_id, ctype, face_frame=None):
        if ctype not in ("in", "out"):
            return {"ok": False, "msg": "参数错误"}
        label = "签到" if ctype == "in" else "签退"
        # 周末/节假日（非上课日）无需考勤，直接拒绝
        with self._lock:
            day_type = self._day_type(datetime.now().date(),
                                      self.settings.get("holidays", []),
                                      self.settings.get("workdays", []))
        if day_type:
            return {"ok": False,
                    "msg": "今日为%s（非上课日），无需考勤" % day_type}
        # 刷脸核验（可选）：支持多帧，取最优结果
        frames = face_frame
        if isinstance(frames, str):
            frames = [frames]
        frames = [f for f in (frames or []) if f][:5]
        face_verified = False
        if frames:
            # 活体检测：多帧画面几乎完全静止时拒绝（防照片/屏幕翻拍代打卡）
            if len(frames) >= 2 and self.settings.get("face_liveness", True):
                live_ok, live_msg, diff = self.face.check_liveness(frames)
                if not live_ok:
                    applog.warn("签到活体检测未通过 student=%s diff=%s"
                                % (student_id, diff))
                    return {"ok": False, "msg": live_msg}
            best = None
            for fr in frames:
                vr = self.face.verify(student_id, fr)
                if vr.get("ok"):
                    face_verified = True
                    break
                if best is None or vr.get("distance", 999) < best.get("distance", 999):
                    best = vr
            if not face_verified:
                applog.warn("刷脸核验未通过 student=%s %s"
                            % (student_id, (best or {}).get("msg", "")))
                return {"ok": False,
                        "msg": "刷脸核验未通过：%s" % (best or {}).get("msg", "")}
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return {"ok": False, "msg": "未上线"}
            name = info["name"]
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            # 每天每人只允许一次签到、一次签退
            for r in self.checkins:
                if (r.get("student_id") == student_id
                        and r.get("type") == ctype
                        and str(r.get("time", "")).startswith(today)):
                    return {"ok": False,
                            "msg": "今天已经%s过了（%s）" % (label, r.get("time", ""))}
            arrive_by = self.settings.get("arrive_by", config.DEFAULT_ARRIVE_BY)
            leave_after = self.settings.get("leave_after",
                                            config.DEFAULT_LEAVE_AFTER)
            hm = now.strftime("%H:%M")
            late = ctype == "in" and hm > arrive_by
            early = ctype == "out" and hm < leave_after
            rec = {"student_id": student_id, "name": name,
                   "type": ctype, "late": late, "early": early,
                   "face_verified": face_verified,
                   "time": now.strftime("%Y-%m-%d %H:%M:%S")}
            self.checkins.append(rec)
            self._save()
        self._broadcast_teachers({"type": "checkin_event", "record": rec})
        applog.info("签到成功 student=%s name=%s type=%s late=%s early=%s face=%s"
                    % (student_id, name, ctype, late, early, face_verified))
        msg = label + "成功"
        if ctype == "in" and late:
            msg += "（迟到）"
        if ctype == "out" and early:
            msg += "（早退）"
        if face_verified:
            msg += "［已刷脸核验］"
        if ctype == "in":
            self._schedule_spotcheck(student_id)
        else:
            with self._lock:
                self._spotcheck_next.pop(student_id, None)
            self._finish_spotcheck(
                student_id, "已取消", "学生已签退，本次抽查结束",
                close_client=True)
        return {"ok": True, "msg": msg, "record": rec}

    # ---------- 不定时人脸抽查 ----------
    def _active_session_ids(self):
        """今天已签到且尚未签退的学生"""
        today = datetime.now().strftime("%Y-%m-%d")
        active = set()
        with self._lock:
            for r in self.checkins:
                if not str(r.get("time", "")).startswith(today):
                    continue
                sid = str(r.get("student_id", ""))
                if r.get("type") == "in":
                    active.add(sid)
                elif r.get("type") == "out":
                    active.discard(sid)
        return active

    def _schedule_spotcheck(self, student_id):
        with self._lock:
            if not self.settings.get("face_spotcheck", True):
                return
            lo = int(self.settings.get("spotcheck_min_minutes",
                                       config.SPOTCHECK_MIN_MINUTES))
            hi = int(self.settings.get("spotcheck_max_minutes",
                                       config.SPOTCHECK_MAX_MINUTES))
            self._spotcheck_next[student_id] = (
                time.time() + random.uniform(lo * 60, hi * 60))

    def _save_face_checks(self):
        # 限制结果记录数量，避免长期使用后文件无限增长
        if len(self.face_checks) > 2000:
            self.face_checks = self.face_checks[-2000:]
        serializable = [{k: v for k, v in r.items() if k != "deadline"}
                        for r in self.face_checks]
        _save_json(config.FACE_CHECKS_FILE, serializable)

    def _emit_face_check(self, rec, finished):
        self._broadcast_teachers({
            "type": "face_check_event", "record": dict(rec),
            "finished": finished})

    def _start_spotcheck(self, student_id):
        """对一名已签到学生发起抽查；随机调度与教师手动抽查共用"""
        student_id = str(student_id or "").strip()
        with self._lock:
            if student_id in self._spotcheck_pending:
                return {"ok": False, "msg": "该学生已有一次待完成的抽查"}
            info = self.online.get(student_id)
            name = (info or self.students.get(student_id) or {}).get(
                "name", student_id)
            rec = {"id": self._face_check_seq, "student_id": student_id,
                   "name": name,
                   "requested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "completed_at": "", "status": "待核验", "detail": ""}
            self._face_check_seq += 1
            self.face_checks.append(rec)
            self._spotcheck_next.pop(student_id, None)
            if info is None:
                rec.update(status="离线", detail="抽查时学生端不在线",
                           completed_at=datetime.now().strftime(
                               "%Y-%m-%d %H:%M:%S"))
                self._save_face_checks()
                finish_now = True
            elif self.face.count(student_id) <= 0:
                rec.update(status="未录入人脸",
                           detail="未录入人脸，无法完成抽查",
                           completed_at=datetime.now().strftime(
                               "%Y-%m-%d %H:%M:%S"))
                self._save_face_checks()
                finish_now = True
            else:
                rec["deadline"] = time.time() + config.SPOTCHECK_TIMEOUT_SECONDS
                self._spotcheck_pending[student_id] = rec
                self._save_face_checks()
                handler = info["handler"]
                finish_now = False
        if finish_now:
            self._emit_face_check(rec, True)
            self._schedule_spotcheck(student_id)
            return {"ok": False, "msg": rec["detail"], "record": dict(rec)}
        push = {"type": "face_spotcheck", "check_id": rec["id"],
                "timeout": config.SPOTCHECK_TIMEOUT_SECONDS}
        try:
            proto.send_msg(handler.request, push)
        except Exception:
            self._finish_spotcheck(student_id, "离线", "抽查消息发送失败")
            return {"ok": False, "msg": "学生连接已断开"}
        self._emit_face_check(rec, False)
        applog.info("发起人脸抽查 student=%s check=%s"
                    % (student_id, rec["id"]))
        return {"ok": True, "msg": "已向 %s 发起人脸抽查" % name,
                "record": dict(rec)}

    def request_spotcheck(self, student_id):
        """教师手动立即抽查，仍要求学生处于已签到未签退状态"""
        student_id = str(student_id or "").strip()
        if not self.settings.get("face_spotcheck", True):
            return {"ok": False, "msg": "请先在考勤设置中启用人脸抽查"}
        if student_id not in self._active_session_ids():
            return {"ok": False, "msg": "该学生今天尚未签到或已经签退"}
        return self._start_spotcheck(student_id)

    def _finish_spotcheck(self, student_id, status, detail,
                          close_client=False):
        with self._lock:
            rec = self._spotcheck_pending.pop(student_id, None)
            if rec is None:
                return False
            rec.pop("deadline", None)
            rec["status"] = status
            rec["detail"] = detail
            rec["completed_at"] = datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S")
            self._save_face_checks()
            info = self.online.get(student_id)
        self._emit_face_check(rec, True)
        if close_client and info is not None:
            try:
                proto.send_msg(info["handler"].request, {
                    "type": "face_spotcheck_cancel",
                    "check_id": rec["id"], "status": status,
                    "detail": detail})
            except Exception:
                pass
        if status != "通过":
            applog.warn("人脸抽查异常 student=%s check=%s status=%s detail=%s"
                        % (student_id, rec["id"], status, detail))
        else:
            applog.info("人脸抽查通过 student=%s check=%s"
                        % (student_id, rec["id"]))
        self._schedule_spotcheck(student_id)
        return True

    def respond_spotcheck(self, student_id, check_id, frames=None, error=""):
        with self._lock:
            rec = self._spotcheck_pending.get(student_id)
            if rec is None or str(rec.get("id")) != str(check_id):
                return {"ok": False, "msg": "本次抽查已结束，无需重复提交"}
        if error:
            self._finish_spotcheck(student_id, "未完成", str(error)[:160])
            return {"ok": True, "passed": False,
                    "msg": "本次抽查未完成，结果已通知教师"}
        frames = [f for f in (frames or []) if f][:5]
        if not frames:
            self._finish_spotcheck(student_id, "未完成", "学生端未提交人脸画面")
            return {"ok": True, "passed": False,
                    "msg": "未采集到人脸，结果已通知教师"}
        if len(frames) >= 2 and self.settings.get("face_liveness", True):
            live_ok, live_msg, _diff = self.face.check_liveness(frames)
            if not live_ok:
                self._finish_spotcheck(student_id, "未通过", live_msg)
                return {"ok": True, "passed": False,
                        "msg": "人脸抽查未通过，结果已通知教师"}
        best = None
        for frame in frames:
            vr = self.face.verify(student_id, frame)
            if vr.get("ok"):
                self._finish_spotcheck(student_id, "通过", "本人核验通过")
                return {"ok": True, "passed": True,
                        "msg": "人脸抽查通过"}
            if best is None or vr.get("distance", 999) < best.get("distance", 999):
                best = vr
        detail = "本人核验未通过：%s" % (best or {}).get("msg", "未知原因")
        self._finish_spotcheck(student_id, "未通过", detail)
        return {"ok": True, "passed": False,
                "msg": "人脸抽查未通过，结果已通知教师"}

    def _spotcheck_loop(self):
        while not self._spotcheck_stop.wait(1.0):
            try:
                now = time.time()
                with self._lock:
                    enabled = self.settings.get("face_spotcheck", True)
                    pending = list(self._spotcheck_pending.items())
                if not enabled:
                    for sid, _rec in pending:
                        self._finish_spotcheck(
                            sid, "已取消", "教师已关闭人脸抽查",
                            close_client=True)
                    continue
                active = self._active_session_ids()
                for sid, rec in pending:
                    if sid not in active:
                        self._finish_spotcheck(
                            sid, "已取消", "学生已签退，本次抽查结束",
                            close_client=True)
                    elif now >= float(rec.get("deadline", 0)):
                        self._finish_spotcheck(
                            sid, "超时", "超过时限未完成人脸核验",
                            close_client=True)
                for sid in active:
                    with self._lock:
                        if sid in self._spotcheck_pending:
                            continue
                        due = self._spotcheck_next.get(sid)
                        if due is None:
                            self._schedule_spotcheck(sid)
                            continue
                    if now >= due:
                        self._start_spotcheck(sid)
                with self._lock:
                    for sid in list(self._spotcheck_next):
                        if sid not in active:
                            self._spotcheck_next.pop(sid, None)
            except Exception as e:
                applog.error("人脸抽查调度异常：%s" % e)

    # ---------- 人脸 ----------
    FACE_LEVELS = {
        "strict": (70, 75),    # (刷脸登录阈值, 本人核验阈值)
        "normal": (80, 85),
        "loose": (95, 100),
    }

    @classmethod
    def face_distances(cls, level):
        return cls.FACE_LEVELS.get(level, cls.FACE_LEVELS["normal"])

    def save_face_settings(self, level):
        if level not in self.FACE_LEVELS:
            return {"ok": False, "msg": "灵敏度参数不合法"}
        login_d, verify_d = self.face_distances(level)
        with self._lock:
            self.settings["face_level"] = level
            _save_json(config.SETTINGS_FILE, self.settings)
            self.face.login_dist = login_d
            self.face.verify_dist = verify_d
            data = self.get_all_data()
        self._broadcast_teachers({"type": "data", "data": data})
        names = {"strict": "严格", "normal": "标准", "loose": "宽松"}
        return {"ok": True,
                "msg": "刷脸灵敏度已设为「%s」（登录阈值 %d / 核验阈值 %d）"
                       % (names[level], login_d, verify_d)}

    def face_enroll(self, role, operator_id, student_id, frames):
        student_id = str(student_id or "").strip()
        if face_engine.is_teacher_face_id(student_id):
            # 教师人脸：只能录入本人教师账号的人脸
            if role != "teacher" or student_id != \
                    face_engine.teacher_face_id(operator_id):
                return {"ok": False, "msg": "只能录入本人教师账号的人脸"}
            if face_engine.teacher_account(student_id) \
                    not in teachers.ensure_accounts():
                return {"ok": False, "msg": "教师账号不存在"}
        else:
            if role == "student" and student_id != operator_id:
                return {"ok": False, "msg": "只能录入自己的人脸"}
            if student_id not in self.students:
                return {"ok": False, "msg": "学生不存在，请先在教师端录入档案"}
        ok, msg, saved = self.face.enroll(student_id, frames)
        if ok:
            self._broadcast_teachers({"type": "data",
                                      "data": self.get_all_data()})
        return {"ok": ok, "msg": msg, "count": saved}

    def face_delete(self, student_id):
        student_id = str(student_id or "").strip()
        self.face.delete(student_id)
        data = self.get_all_data()
        self._broadcast_teachers({"type": "data", "data": data})
        return {"ok": True, "msg": "已删除该学生的人脸样本"}

    def face_identify(self, frames):
        if isinstance(frames, str):
            frames = [frames]
        frames = [f for f in (frames or []) if f][:5]
        if not frames:
            return {"ok": False, "msg": "没有收到图像"}
        best = None
        for fr in frames:
            res = self.face.identify(fr)
            if res.get("ok"):
                sid = res["student_id"]
                if face_engine.is_teacher_face_id(sid):
                    # 识别到教师人脸：签发教师登录凭证
                    account = face_engine.teacher_account(sid)
                    if account not in teachers.ensure_accounts():
                        best = {"ok": False, "msg": "识别到的教师账号已不存在"}
                        continue
                    res["role"] = "teacher"
                    res["teacher"] = account
                    res["name"] = account
                else:
                    info = self.students.get(sid, {})
                    res["name"] = info.get("name", "")
                    res["role"] = "student"
                # 签发刷脸登录凭证（24 小时有效，可用于断线重连）
                token = secrets.token_urlsafe(18)
                self._face_tokens = {
                    t: r for t, r in self._face_tokens.items()
                    if r.get("exp", 0) >= time.time()}
                self._face_tokens[token] = {"sid": sid, "role": res["role"],
                                            "exp": time.time() + 86400}
                res["face_token"] = token
                return res
            if best is None or res.get("distance", 999) < best.get("distance", 999):
                best = res
        return best or {"ok": False, "msg": "识别失败"}

    def face_photo(self, student_id):
        photo = self.face.photo_b64(student_id)
        if not photo:
            return {"ok": False, "msg": "该学生尚未录入人脸"}
        return {"ok": True, "photo": photo}

    # ---------- 考勤设置 ----------
    @staticmethod
    def _normalize_hm(value):
        value = (value or "").strip().replace("：", ":")
        parts = value.split(":")
        if len(parts) != 2:
            return None
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            return None
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return None
        return "%02d:%02d" % (h, m)

    @staticmethod
    def _is_workday(d, holidays=(), workdays=()):
        """判断某天是否为应到工作日（含内置法定节假日/调休，自定义优先）"""
        return config.day_type(d, holidays, workdays) == ""

    @staticmethod
    def _day_type(d, holidays=(), workdays=()):
        """返回某天非上课原因：''=上课日，'周末' / '节假日' / '法定节假日'"""
        return config.day_type(d, holidays, workdays)

    @staticmethod
    def _norm_date_list(values):
        """规范化日期列表；格式非法返回 None"""
        out = []
        for v in (values or []):
            v = str(v).strip()
            if not v:
                continue
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                return None
            if v not in out:
                out.append(v)
        return sorted(out)

    def save_settings(self, arrive_by, leave_after, holidays=None,
                      workdays=None, face_liveness=None, face_spotcheck=None,
                      spotcheck_min_minutes=None, spotcheck_max_minutes=None):
        a = self._normalize_hm(arrive_by)
        l = self._normalize_hm(leave_after)
        if not a or not l:
            return {"ok": False, "msg": "时间格式应为 HH:MM，例如 09:00"}
        if a >= l:
            return {"ok": False, "msg": "应到时间必须早于离开时间"}
        hol = None
        wd = None
        if holidays is not None:
            hol = self._norm_date_list(holidays)
            if hol is None:
                return {"ok": False,
                        "msg": "节假日日期格式应为 YYYY-MM-DD，每行一个"}
        if workdays is not None:
            wd = self._norm_date_list(workdays)
            if wd is None:
                return {"ok": False,
                        "msg": "调休上班日格式应为 YYYY-MM-DD，每行一个"}
        lo = hi = None
        if spotcheck_min_minutes is not None or spotcheck_max_minutes is not None:
            try:
                lo = int(spotcheck_min_minutes)
                hi = int(spotcheck_max_minutes)
            except (TypeError, ValueError):
                return {"ok": False, "msg": "抽查间隔应为整数分钟"}
            if not (1 <= lo <= hi <= 180):
                return {"ok": False,
                        "msg": "抽查间隔应满足 1 ≤ 最短间隔 ≤ 最长间隔 ≤ 180 分钟"}
        with self._lock:
            self.settings["arrive_by"] = a
            self.settings["leave_after"] = l
            if hol is not None:
                self.settings["holidays"] = hol
            if wd is not None:
                self.settings["workdays"] = wd
            if face_liveness is not None:
                self.settings["face_liveness"] = bool(face_liveness)
            if face_spotcheck is not None:
                self.settings["face_spotcheck"] = bool(face_spotcheck)
            if lo is not None:
                self.settings["spotcheck_min_minutes"] = lo
                self.settings["spotcheck_max_minutes"] = hi
            if face_spotcheck is not None or lo is not None:
                self._spotcheck_next.clear()
            _save_json(config.SETTINGS_FILE, self.settings)
            data = self.get_all_data()
            handlers = [info["handler"] for info in self.online.values()]
            hol_now = list(self.settings.get("holidays", []))
            wd_now = list(self.settings.get("workdays", []))
            today_type = self._day_type(datetime.now().date(),
                                        hol_now, wd_now)
        self._broadcast_teachers({"type": "data", "data": data})
        if face_spotcheck is False:
            for sid in list(self._spotcheck_pending):
                self._finish_spotcheck(
                    sid, "已取消", "教师已关闭人脸抽查", close_client=True)
        push = {"type": "settings_update",
                "arrive_by": a, "leave_after": l,
                "holidays": hol_now, "workdays": wd_now,
                "today_day_type": today_type,
                "face_spotcheck": bool(self.settings.get("face_spotcheck", True))}
        for h in handlers:
            try:
                proto.send_msg(h.request, push)
            except Exception:
                pass
        return {"ok": True, "msg": "已保存：应到 %s，离开 %s" % (a, l)}

    # ---------- 请假 ----------
    def _leave_public(self, lv):
        d = dict(lv)
        d.pop("_internal", None)
        return d

    def leave_request(self, student_id, date, reason):
        date = (date or "").strip() or datetime.now().strftime("%Y-%m-%d")
        reason = (reason or "").strip()[:200]
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return {"ok": False, "msg": "未上线"}
            for lv in self.leaves:
                if (lv.get("student_id") == student_id and lv.get("date") == date
                        and lv.get("status") in ("待批准", "已批准")):
                    return {"ok": False,
                            "msg": "%s 已有请假记录（%s）" % (date, lv.get("status"))}
            lv = {"id": self._leave_seq, "student_id": student_id,
                  "name": info["name"], "date": date, "reason": reason,
                  "status": "待批准", "by_teacher": False,
                  "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "reviewed": ""}
            self._leave_seq += 1
            self.leaves.append(lv)
            _save_json(config.LEAVES_FILE, self.leaves)
            data = self.get_all_data()
        self._broadcast_teachers({"type": "data", "data": data})
        return {"ok": True, "msg": "请假申请已提交，等待老师批准"}

    def add_leave(self, student_id, date, reason):
        """教师直接代登记请假（自动批准）"""
        student_id = str(student_id or "").strip()
        date = (date or "").strip() or datetime.now().strftime("%Y-%m-%d")
        reason = (reason or "").strip()[:200]
        with self._lock:
            info = self.students.get(student_id)
            if info is None:
                return {"ok": False, "msg": "学生不存在，请先录入档案"}
            for lv in self.leaves:
                if (lv.get("student_id") == student_id and lv.get("date") == date
                        and lv.get("status") == "已批准"):
                    return {"ok": False, "msg": "%s 已登记过请假" % date}
            lv = {"id": self._leave_seq, "student_id": student_id,
                  "name": info.get("name", ""), "date": date, "reason": reason,
                  "status": "已批准", "by_teacher": True,
                  "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "reviewed": ""}
            self._leave_seq += 1
            self.leaves.append(lv)
            _save_json(config.LEAVES_FILE, self.leaves)
            data = self.get_all_data()
            handler = self.online.get(student_id, {}).get("handler")
        self._broadcast_teachers({"type": "data", "data": data})
        if handler is not None:
            try:
                proto.send_msg(handler.request,
                               {"type": "leave_result", "leave": lv})
            except Exception:
                pass
        return {"ok": True, "msg": "已为 %s 登记请假（%s）" % (lv["name"], date)}

    def review_leave(self, leave_id, status):
        if status not in ("已批准", "已拒绝"):
            return {"ok": False, "msg": "状态不合法"}
        with self._lock:
            target = None
            for lv in self.leaves:
                if lv.get("id") == leave_id:
                    target = lv
                    break
            if target is None:
                return {"ok": False, "msg": "未找到该请假记录"}
            target["status"] = status
            target["reviewed"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_json(config.LEAVES_FILE, self.leaves)
            data = self.get_all_data()
            handler = self.online.get(target["student_id"], {}).get("handler")
            snapshot = dict(target)
        self._broadcast_teachers({"type": "data", "data": data})
        if handler is not None:
            try:
                proto.send_msg(handler.request,
                               {"type": "leave_result", "leave": snapshot})
            except Exception:
                pass
        return {"ok": True, "msg": "请假已%s" % status}

    # ---------- 签到记录删除 ----------
    def delete_checkins(self, records):
        """删除指定的签到记录；records 为 [{student_id, time, type}, ...]"""
        if not records:
            return {"ok": False, "msg": "未选择要删除的记录"}
        with self._lock:
            keys = {(str(r.get("student_id", "")), str(r.get("time", "")),
                     str(r.get("type", ""))) for r in records}
            before = len(self.checkins)
            self.checkins = [
                r for r in self.checkins
                if (str(r.get("student_id", "")), str(r.get("time", "")),
                    str(r.get("type", ""))) not in keys]
            removed = before - len(self.checkins)
            if removed <= 0:
                return {"ok": False, "msg": "未找到要删除的记录"}
            self._save()
            data = self.get_all_data()
        self._broadcast_teachers({"type": "data", "data": data})
        return {"ok": True, "msg": "已删除 %d 条签到记录" % removed,
                "removed": removed}

    def delete_leave(self, leave_id):
        with self._lock:
            target = None
            for lv in self.leaves:
                if lv.get("id") == leave_id:
                    target = lv
                    break
            if target is None:
                return {"ok": False, "msg": "未找到该请假记录"}
            self.leaves.remove(target)
            _save_json(config.LEAVES_FILE, self.leaves)
            data = self.get_all_data()
        self._broadcast_teachers({"type": "data", "data": data})
        return {"ok": True, "msg": "请假记录已删除"}

    # ---------- 项目上报 ----------
    def add_project(self, student_id, title, desc, progress):
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return {"ok": False, "msg": "未上线"}
            name = info["name"]
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            proj = {"student_id": student_id, "name": name,
                    "title": title, "desc": desc, "progress": progress,
                    "status": "待评审", "review": "", "time": now}
            self.projects.append(proj)
            self._save()
        self._broadcast_teachers({"type": "project_event", "project": proj})
        return {"ok": True, "msg": "项目已上报"}

    def review_project(self, student_id, ptime, status, comment):
        """教师点评项目，并实时反馈给对应学生（若在线）"""
        with self._lock:
            target = None
            for p in self.projects:
                if (p.get("student_id") == student_id
                        and p.get("time") == ptime):
                    target = p
                    break
            if target is None:
                return {"ok": False, "msg": "未找到该上报记录"}
            target["status"] = status or "已评审"
            target["review"] = comment
            target["reviewed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._save()
            snapshot = dict(target)
            handler = self.online.get(student_id, {}).get("handler")
        self._broadcast_teachers({"type": "project_update", "project": snapshot})
        if handler is not None:
            try:
                proto.send_msg(handler.request,
                               {"type": "project_review", "project": snapshot})
            except Exception:
                pass
        return {"ok": True, "msg": "点评已保存并已通知学生"}

    def delete_projects(self, records):
        """删除指定的项目上报记录；records 为 [{student_id, time, title}, ...]"""
        if not records:
            return {"ok": False, "msg": "未选择要删除的项目记录"}
        pushes = {}
        with self._lock:
            keys = {(str(r.get("student_id", "")), str(r.get("time", "")),
                     str(r.get("title", ""))) for r in records}
            before = len(self.projects)
            removed_rows = [
                p for p in self.projects
                if (str(p.get("student_id", "")), str(p.get("time", "")),
                    str(p.get("title", ""))) in keys]
            self.projects = [
                p for p in self.projects
                if (str(p.get("student_id", "")), str(p.get("time", "")),
                    str(p.get("title", ""))) not in keys]
            removed = before - len(self.projects)
            if removed <= 0:
                return {"ok": False, "msg": "未找到要删除的项目记录"}
            self._save()
            data = self.get_all_data()
            for p in removed_rows:
                sid = str(p.get("student_id", ""))
                handler = self.online.get(sid, {}).get("handler")
                if handler is not None:
                    pushes.setdefault(handler, []).append(
                        {"student_id": sid, "time": p.get("time", ""),
                         "title": p.get("title", "")})
        self._broadcast_teachers({"type": "data", "data": data})
        for handler, items in pushes.items():
            try:
                proto.send_msg(handler.request,
                               {"type": "project_deleted", "items": items})
            except Exception:
                pass
        return {"ok": True, "msg": "已删除 %d 条项目记录" % removed,
                "removed": removed}

    # ---------- 公告 ----------
    def announce(self, text):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "msg": "公告内容不能为空"}
        with self._lock:
            handlers = [info["handler"] for info in self.online.values()]
        sent = 0
        msg = {"type": "announce", "text": text,
               "time": datetime.now().strftime("%H:%M:%S")}
        for h in handlers:
            try:
                proto.send_msg(h.request, msg)
                sent += 1
            except Exception:
                pass
        return {"ok": True, "msg": "已发送给 %d 名在线学生" % sent}

    def send_private_message(self, student_id, text, teacher_name=""):
        """教师向单一在线学生发送消息（学生端实时弹窗显示）"""
        student_id = str(student_id or "").strip()
        text = (text or "").strip()
        if not student_id:
            return {"ok": False, "msg": "请先选择要发送的学生"}
        if not text:
            return {"ok": False, "msg": "消息内容不能为空"}
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                # 学生不在线：若已录入档案则存入离线消息队列，上线后自动送达
                roster = self.students.get(student_id)
                if roster is None:
                    return {"ok": False, "msg": "该学生不存在，请先录入学生档案"}
                rec = {"student_id": student_id, "text": text,
                       "from": teacher_name or "教师",
                       "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                self.offline_messages.append(rec)
                _save_json(config.PENDING_MESSAGES_FILE, self.offline_messages)
                applog.info("离线留言已保存 student=%s by=%s"
                            % (student_id, teacher_name))
                return {"ok": True, "offline": True,
                        "msg": "%s（%s）当前离线，消息已保存，上线后自动送达"
                               % (roster.get("name", ""), student_id)}
            handler = info["handler"]
            name = info.get("name", student_id)
        msg = {"type": "private_msg", "text": text,
               "from": teacher_name or "教师",
               "time": datetime.now().strftime("%H:%M:%S")}
        try:
            proto.send_msg(handler.request, msg)
        except Exception:
            return {"ok": False, "msg": "发送失败：学生连接已断开"}
        applog.info("私信发送 student=%s by=%s" % (student_id, teacher_name))
        return {"ok": True, "msg": "消息已发送给 %s（%s）" % (name, student_id)}

    # ---------- 考勤统计 ----------
    def attendance_report(self, start_date, end_date):
        """按学生在指定日期区间统计出勤
        应到天数按区间内的周一至周五计算；出勤率 = 出勤天数 / (应到 - 请假)
        """
        try:
            d1 = datetime.strptime(str(start_date), "%Y-%m-%d").date()
            d2 = datetime.strptime(str(end_date), "%Y-%m-%d").date()
        except Exception:
            return {"ok": False, "msg": "日期格式应为 YYYY-MM-DD"}
        if d1 > d2:
            d1, d2 = d2, d1
        with self._lock:
            settings = dict(self.settings)
        holidays = settings.get("holidays", [])
        workdays = settings.get("workdays", [])
        weekdays = 0
        cur = d1
        while cur <= d2:
            if self._is_workday(cur, holidays, workdays):
                weekdays += 1
            cur += timedelta(days=1)
        with self._lock:
            students = dict(self.students)
            checkins = list(self.checkins)
            leaves = list(self.leaves)
        rows = []
        for sid in sorted(students):
            in_days = set()
            late = early = face_cnt = 0
            for r in checkins:
                if r.get("student_id") != sid:
                    continue
                try:
                    day = datetime.strptime(
                        str(r.get("time", ""))[:10], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if not (d1 <= day <= d2):
                    continue
                # 只统计上课日的记录（周末/节假日不计入出勤与迟到早退）
                if not self._is_workday(day, holidays, workdays):
                    continue
                if r.get("type") == "in":
                    in_days.add(day)
                    if r.get("late"):
                        late += 1
                    if r.get("face_verified"):
                        face_cnt += 1
                elif r.get("type") == "out" and r.get("early"):
                    early += 1
            leave_days = set()
            for lv in leaves:
                if lv.get("student_id") != sid \
                        or lv.get("status") != "已批准":
                    continue
                try:
                    day = datetime.strptime(
                        str(lv.get("date", "")), "%Y-%m-%d").date()
                except ValueError:
                    continue
                if d1 <= day <= d2 and self._is_workday(day, holidays,
                                                        workdays):
                    leave_days.add(day)
            attend = len(in_days)
            leave_n = len(leave_days)
            due = max(0, weekdays - leave_n)
            absent = max(0, due - attend)
            rate = round(attend * 100.0 / due, 1) if due else 0.0
            rows.append({"student_id": sid,
                         "name": students[sid].get("name", ""),
                         "attend": attend, "late": late, "early": early,
                         "leave": leave_n, "absent": absent,
                         "rate": rate, "face": face_cnt})
        return {"ok": True, "start": d1.strftime("%Y-%m-%d"),
                "end": d2.strftime("%Y-%m-%d"), "weekdays": weekdays,
                "rows": rows}

    # ---------- 个人月度签到统计 ----------
    def monthly_report(self, student_id, year):
        """按学生统计某一年 1~12 月的签到情况（用于月度图表）"""
        student_id = str(student_id or "").strip()
        if not student_id or student_id not in self.students:
            return {"ok": False, "msg": "请选择要查看的学生"}
        try:
            year = int(year)
        except Exception:
            return {"ok": False, "msg": "年份格式不正确"}
        if year < 2000 or year > 2100:
            return {"ok": False, "msg": "年份超出范围"}
        today = datetime.now().date()
        with self._lock:
            settings = dict(self.settings)
            name = self.students[student_id].get("name", "")
            checkins = [r for r in self.checkins
                        if r.get("student_id") == student_id]
            leaves = [lv for lv in self.leaves
                      if lv.get("student_id") == student_id
                      and lv.get("status") == "已批准"]
        holidays = settings.get("holidays", [])
        workdays_list = settings.get("workdays", [])
        rows = []
        for m in range(1, 13):
            first = date(year, m, 1)
            last = date(year, m, calendar.monthrange(year, m)[1])
            # 应到工作日（未来月份记 0，当月只统计到今天；含节假日/调休设置）
            if first > today:
                workdays = 0
            else:
                end = min(last, today)
                workdays = sum(1 for d in range(1, end.day + 1)
                               if self._is_workday(date(year, m, d),
                                                   holidays, workdays_list))
            prefix = "%04d-%02d" % (year, m)
            workday_strs = {date(year, m, d).strftime("%Y-%m-%d")
                            for d in range(1, last.day + 1)
                            if self._is_workday(date(year, m, d),
                                                holidays, workdays_list)}
            in_days = set()
            late = early = face = 0
            for r in checkins:
                if not str(r.get("time", "")).startswith(prefix):
                    continue
                day_s = str(r.get("time", ""))[:10]
                # 只统计上课日（周末/节假日不计入）
                if day_s not in workday_strs:
                    continue
                if r.get("type") == "in":
                    in_days.add(day_s)
                    if r.get("late"):
                        late += 1
                    if r.get("face_verified"):
                        face += 1
                elif r.get("type") == "out" and r.get("early"):
                    early += 1
            leave_days = {str(lv.get("date", ""))[:10] for lv in leaves
                          if str(lv.get("date", "")).startswith(prefix)
                          and str(lv.get("date", ""))[:10] in workday_strs}
            attend = len(in_days)
            leave_n = len(leave_days)
            due = max(0, workdays - leave_n)
            absent = max(0, due - attend)
            rate = round(attend * 100.0 / due, 1) if due else 0.0
            rows.append({"month": m, "workdays": workdays,
                         "attend": attend, "late": late, "early": early,
                         "leave": leave_n, "absent": absent,
                         "rate": rate, "face": face})
        return {"ok": True, "student_id": student_id, "name": name,
                "year": year, "rows": rows,
                "total_attend": sum(r["attend"] for r in rows),
                "total_late": sum(r["late"] for r in rows),
                "total_early": sum(r["early"] for r in rows),
                "total_leave": sum(r["leave"] for r in rows),
                "total_absent": sum(r["absent"] for r in rows),
                "total_face": sum(r["face"] for r in rows)}

    # ---------- 教师端数据 ----------
    def get_all_data(self):
        with self._lock:
            # 下发给教师端时不包含密码哈希，仅提供「是否已设置」
            students = {}
            for sid, info in self.students.items():
                row = {k: v for k, v in info.items() if k != "password"}
                row["has_password"] = bool(info.get("password"))
                students[sid] = row
            return {"students": students,
                    "checkins": list(self.checkins),
                    "face_checks": [{k: v for k, v in r.items()
                                     if k != "deadline"}
                                    for r in self.face_checks],
                    "projects": list(self.projects),
                    "settings": dict(self.settings),
                    "leaves": list(self.leaves),
                    "roster_history": [{"time": e.get("time", ""),
                                        "action": e.get("action", "")}
                                       for e in self.roster_history],
                    "faces": self.face.status(),
                    "online": self._online_snapshot()}

    # ---------- 屏幕中转 ----------
    @staticmethod
    def _effective_mode(info):
        """只要有一个订阅者要高清，就下发高清流"""
        for modes in info["subscribers"].values():
            if "full" in modes:
                return "full"
        return "thumb"

    def screen_start(self, teacher_handler, student_id, mode="full"):
        mode = "full" if mode == "full" else "thumb"
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return {"ok": False, "msg": "学生不在线"}
            info["subscribers"].setdefault(teacher_handler, set()).add(mode)
            eff = self._effective_mode(info)
            if not info["screen_on"]:
                info["screen_on"] = True
                info["mode"] = eff
                try:
                    proto.send_msg(info["handler"].request,
                                   {"type": "screen_start", "mode": eff})
                except Exception:
                    return {"ok": False, "msg": "下发失败"}
            elif eff != info.get("mode"):
                info["mode"] = eff
                try:
                    proto.send_msg(info["handler"].request,
                                   {"type": "screen_mode", "mode": eff})
                except Exception:
                    pass
        return {"ok": True, "msg": "已请求屏幕"}

    def screen_stop(self, teacher_handler, student_id, mode=None):
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return
            modes = info["subscribers"].get(teacher_handler)
            if modes is not None:
                if mode in ("full", "thumb"):
                    modes.discard(mode)
                    if not modes:
                        info["subscribers"].pop(teacher_handler, None)
                else:
                    info["subscribers"].pop(teacher_handler, None)
            if not info["subscribers"]:
                if info["screen_on"]:
                    info["screen_on"] = False
                    info["mode"] = None
                    try:
                        proto.send_msg(info["handler"].request,
                                       {"type": "screen_stop"})
                    except Exception:
                        pass
            else:
                eff = self._effective_mode(info)
                if eff != info.get("mode"):
                    info["mode"] = eff
                    try:
                        proto.send_msg(info["handler"].request,
                                       {"type": "screen_mode", "mode": eff})
                    except Exception:
                        pass

    def screen_stop_all(self, teacher_handler):
        with self._lock:
            for sid, info in self.online.items():
                self.screen_stop(teacher_handler, sid)

    def relay_screen(self, student_id, frame_data):
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return
            subs = list(info["subscribers"].keys())
            name = info["name"]
        if not subs:
            return
        # 一帧只序列化一次，多个订阅者复用同一份字节，降低服务器 CPU
        payload = proto.encode_msg({"type": "screen_frame",
                                    "student_id": student_id,
                                    "name": name,
                                    "frame": frame_data})
        for sub in subs:
            try:
                sub.request.sendall(payload)
            except Exception:
                pass

    # ---------- 教师 ----------
    def teacher_login(self, handler, username, password, addr, face_token=None):
        if face_token:
            rec = self._face_tokens.get(face_token)
            if not rec or rec.get("role") != "teacher" \
                    or rec.get("sid") != face_engine.teacher_face_id(username) \
                    or rec.get("exp", 0) < time.time():
                return {"ok": False, "msg": "刷脸凭证已失效，请重新刷脸登录"}
        elif not teachers.verify(username, password):
            return {"ok": False, "msg": "账号或密码错误"}
        with self._lock:
            # 顶号：同账号在其他窗口登录时，断开旧连接
            for h, info in list(self.teachers.items()):
                if info.get("name") == username and h is not handler:
                    try:
                        proto.send_msg(h.request,
                                       {"type": "kicked",
                                        "msg": "该账号已在另一处登录，本窗口已退出"})
                    except Exception:
                        pass
                    try:
                        h.request.close()
                    except Exception:
                        pass
                    self.teachers.pop(h, None)
                    try:
                        self.screen_stop_all(h)
                    except Exception:
                        pass
            self.teachers[handler] = {"name": username,
                                      "last_seen": time.time(), "addr": addr}
        return {"ok": True, "msg": "登录成功", "data": self.get_all_data()}

    def teacher_logout(self, handler):
        with self._lock:
            self.teachers.pop(handler, None)
            self.screen_stop_all(handler)

    # ---------- 学生档案 ----------
    def _push_roster_history(self, action):
        """修改学生档案前保存上一版快照（调用方需已持有锁）"""
        entry = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "action": action,
                 "students": json.loads(json.dumps(self.students,
                                                   ensure_ascii=False))}
        self.roster_history.append(entry)
        self.roster_history = self.roster_history[-20:]
        _save_json(config.ROSTER_HISTORY_FILE, self.roster_history)

    def undo_roster(self):
        """撤销上一次学生档案修改，恢复到修改前的状态"""
        with self._lock:
            if not self.roster_history:
                return {"ok": False, "msg": "没有可撤销的修改"}
            entry = self.roster_history.pop()
            _save_json(config.ROSTER_HISTORY_FILE, self.roster_history)
            self.students = entry.get("students", {})
            self._save()
            removed_online = [sid for sid in self.online
                              if sid not in self.students]
            data = self.get_all_data()
        for sid in removed_online:
            self.kick_student(sid)
        self._notify_online()
        self._broadcast_teachers({"type": "data", "data": data})
        return {"ok": True, "msg": "已撤销：%s" % entry.get("action", "")}

    def save_student(self, student_id, name, password=None):
        """教师端添加/修改学生资料（学号已存在则更新姓名/密码）"""
        student_id = str(student_id).strip()
        name = name.strip()
        password = (password or "").strip()
        if not student_id or not name:
            return {"ok": False, "msg": "学号和姓名不能为空"}
        with self._lock:
            if student_id in self.students:
                info = self.students[student_id]
                old_name = info.get("name", "")
                # 密码以哈希保存，无法直接比较；用校验判断是否真的变了
                pwd_changed = bool(password) and not passwords.verify_password(
                    info.get("password"), password)
                if old_name == name and not pwd_changed:
                    return {"ok": True, "msg": "内容未变化（%s）" % name}
                action = "修改学生 %s（%s）" % (name, student_id)
                if old_name != name:
                    action += " 姓名：%s → %s" % (old_name, name)
                if pwd_changed:
                    action += " 重置密码"
                self._push_roster_history(action)
                info["name"] = name
                if pwd_changed:
                    info["password"] = passwords.hash_password(password)
                msg = "已更新学生：%s（%s）" % (name, student_id)
            else:
                pwd = password or config.DEFAULT_STUDENT_PASSWORD
                self._push_roster_history("添加学生 %s（%s）" % (name, student_id))
                self.students[student_id] = {
                    "name": name, "password": passwords.hash_password(pwd),
                    "registered": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                msg = "已添加学生：%s（%s），初始密码 %s" % (name, student_id, pwd)
            # 若该学生在线，同步更新在线列表中的姓名
            if student_id in self.online:
                self.online[student_id]["name"] = name
            self._save()
        self._notify_online()
        self._broadcast_teachers({"type": "data", "data": self.get_all_data()})
        return {"ok": True, "msg": msg}

    def save_students(self, items):
        """教师端批量导入/更新学生资料"""
        added = updated = 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            # 先判断是否真的有变化，避免无效快照
            has_change = False
            for it in items or []:
                sid = str(it.get("student_id", "")).strip()
                name = str(it.get("name", "")).strip()
                if not sid or not name:
                    continue
                if sid not in self.students or \
                        self.students[sid].get("name") != name or \
                        (it.get("password") and
                         not passwords.verify_password(
                             self.students[sid].get("password"),
                             str(it.get("password")).strip())):
                    has_change = True
                    break
            if has_change:
                total = len([it for it in (items or []) if it.get("student_id")])
                self._push_roster_history("批量导入学生（%d 条）" % total)
            for it in items or []:
                sid = str(it.get("student_id", "")).strip()
                name = str(it.get("name", "")).strip()
                if not sid or not name:
                    continue
                pwd = str(it.get("password", "")).strip()
                if sid in self.students:
                    info = self.students[sid]
                    changed = False
                    if info.get("name") != name:
                        info["name"] = name
                        changed = True
                    if pwd and not passwords.verify_password(
                            info.get("password"), pwd):
                        info["password"] = passwords.hash_password(pwd)
                        changed = True
                    if changed:
                        updated += 1
                    if sid in self.online:
                        self.online[sid]["name"] = name
                else:
                    self.students[sid] = {
                        "name": name,
                        "password": passwords.hash_password(
                            pwd or config.DEFAULT_STUDENT_PASSWORD),
                        "registered": now}
                    added += 1
            self._save()
        self._notify_online()
        self._broadcast_teachers({"type": "data", "data": self.get_all_data()})
        return {"ok": True,
                "msg": "批量导入完成：新增 %d 人，更新 %d 人" % (added, updated)}

    def delete_student(self, student_id):
        """教师端删除学生资料；若该学生在线则同时断开"""
        student_id = str(student_id).strip()
        with self._lock:
            if student_id not in self.students:
                return {"ok": False, "msg": "该学生不存在"}
            name = self.students[student_id].get("name", student_id)
            self._push_roster_history("删除学生 %s（%s）" % (name, student_id))
            del self.students[student_id]
            self._save()
            online = student_id in self.online
        if online:
            self.kick_student(student_id)
        self._broadcast_teachers({"type": "data", "data": self.get_all_data()})
        return {"ok": True,
                "msg": "已删除学生：%s（%s）%s" % (name, student_id,
                                             "，并已断开连接" if online else "")}

    def kick_student(self, student_id):
        with self._lock:
            info = self.online.get(student_id)
            if not info:
                return {"ok": False, "msg": "学生不在线"}
            try:
                proto.send_msg(info["handler"].request,
                               {"type": "kicked"})
            except Exception:
                pass
            try:
                info["handler"].request.close()
            except Exception:
                pass
        return {"ok": True, "msg": "已断开 %s" % info["name"]}


# ------------------- Socket 服务 -------------------
class ThreadingSigninServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler_cls, server_ref):
        self.server_ref = server_ref
        super().__init__(addr, handler_cls)


class ClientHandler(socketserver.BaseRequestHandler):
    def handle(self):
        svr: SigninServer = self.server.server_ref
        role = None
        student_id = None
        teacher_name = None
        try:
            self.request.settimeout(config.CLIENT_TIMEOUT)
            while True:
                msg = proto.recv_msg(self.request)
                if msg is None:
                    break
                mtype = msg.get("type")
                if mtype == "student_preauth":
                    res = svr.student_preauth(msg.get("student_id", ""),
                                              msg.get("password", ""))
                    proto.send_msg(self.request, res)
                elif mtype == "student_login":
                    student_id = str(msg.get("student_id", "")).strip()
                    res = svr.student_login(self, student_id,
                                            msg.get("password", ""),
                                            self.client_address[0],
                                            msg.get("face_token"))
                    if res.get("ok"):
                        role = "student"
                    proto.send_msg(self.request, res)
                elif mtype == "teacher_login":
                    role = "teacher"
                    res = svr.teacher_login(self, msg.get("username", ""),
                                            msg.get("password", ""),
                                            self.client_address[0],
                                            msg.get("face_token"))
                    proto.send_msg(self.request, res)
                    if not res.get("ok"):
                        return
                    teacher_name = msg.get("username", "")
                elif mtype == "heartbeat":
                    with svr._lock:
                        if role == "student" and student_id in svr.online:
                            svr.online[student_id]["last_seen"] = time.time()
                        elif role == "teacher" and self in svr.teachers:
                            svr.teachers[self]["last_seen"] = time.time()
                elif mtype == "checkin":
                    if role == "student":
                        res = svr.do_checkin(student_id, msg.get("ctype"),
                                             msg.get("faces") or msg.get("face"))
                        proto.send_msg(self.request, res)
                elif mtype == "face_spotcheck_response":
                    if role == "student":
                        res = svr.respond_spotcheck(
                            student_id, msg.get("check_id"),
                            frames=msg.get("frames") or [],
                            error=msg.get("error", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "spotcheck_now":
                    if role == "teacher":
                        res = svr.request_spotcheck(msg.get("student_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "project_report":
                    if role == "student":
                        res = svr.add_project(student_id,
                                              msg.get("title", ""),
                                              msg.get("desc", ""),
                                              msg.get("progress", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "screen_frame":
                    if role == "student":
                        svr.relay_screen(student_id, msg.get("frame", ""))
                elif mtype == "get_data":
                    if role == "teacher":
                        proto.send_msg(self.request,
                                       {"type": "data",
                                        "data": svr.get_all_data()})
                elif mtype == "screen_start":
                    if role == "teacher":
                        res = svr.screen_start(self, msg.get("student_id"),
                                               msg.get("mode", "full"))
                        proto.send_msg(self.request, res)
                elif mtype == "screen_stop":
                    if role == "teacher":
                        svr.screen_stop(self, msg.get("student_id"),
                                        msg.get("mode"))
                elif mtype == "kick":
                    if role == "teacher":
                        res = svr.kick_student(msg.get("student_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "save_student":
                    if role == "teacher":
                        res = svr.save_student(msg.get("student_id"),
                                               msg.get("name", ""),
                                               msg.get("password"))
                        proto.send_msg(self.request, res)
                elif mtype == "delete_student":
                    if role == "teacher":
                        res = svr.delete_student(msg.get("student_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "undo_roster":
                    if role == "teacher":
                        res = svr.undo_roster()
                        proto.send_msg(self.request, res)
                elif mtype == "change_password":
                    if role == "student":
                        res = svr.change_password(
                            student_id, msg.get("old_password", ""),
                            msg.get("new_password", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "change_teacher_password":
                    if role == "teacher":
                        res = teachers.set_password(
                            teacher_name, msg.get("old_password", ""),
                            msg.get("new_password", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "monthly_report":
                    if role == "teacher":
                        res = svr.monthly_report(msg.get("student_id"),
                                                 msg.get("year"))
                        proto.send_msg(self.request, res)
                elif mtype == "attendance_report":
                    if role == "teacher":
                        proto.send_msg(self.request, svr.attendance_report(
                            msg.get("start", ""), msg.get("end", "")))
                elif mtype == "face_identify":
                    # 刷脸登录：登录前也可调用
                    if role in (None, "student"):
                        res = svr.face_identify(msg.get("frames")
                                                or msg.get("frame"))
                        proto.send_msg(self.request, res)
                elif mtype == "save_face_settings":
                    if role == "teacher":
                        res = svr.save_face_settings(msg.get("level", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "face_enroll":
                    if role in ("student", "teacher"):
                        operator = student_id if role == "student" \
                            else teacher_name
                        res = svr.face_enroll(role, operator,
                                              msg.get("student_id"),
                                              msg.get("frames", []))
                        proto.send_msg(self.request, res)
                elif mtype == "face_delete":
                    if role == "teacher":
                        res = svr.face_delete(msg.get("student_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "face_photo":
                    if role in ("teacher", "student"):
                        res = svr.face_photo(msg.get("student_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "save_students":
                    if role == "teacher":
                        res = svr.save_students(msg.get("students", []))
                        proto.send_msg(self.request, res)
                elif mtype == "review_project":
                    if role == "teacher":
                        res = svr.review_project(msg.get("student_id"),
                                                 msg.get("time"),
                                                 msg.get("status", ""),
                                                 msg.get("comment", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "announce":
                    if role == "teacher":
                        res = svr.announce(msg.get("text", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "private_msg":
                    if role == "teacher":
                        res = svr.send_private_message(
                            msg.get("student_id"), msg.get("text", ""),
                            teacher_name)
                        proto.send_msg(self.request, res)
                elif mtype == "save_settings":
                    if role == "teacher":
                        res = svr.save_settings(
                            msg.get("arrive_by"), msg.get("leave_after"),
                            holidays=msg.get("holidays"),
                            workdays=msg.get("workdays"),
                            face_liveness=msg.get("face_liveness"),
                            face_spotcheck=msg.get("face_spotcheck"),
                            spotcheck_min_minutes=msg.get(
                                "spotcheck_min_minutes"),
                            spotcheck_max_minutes=msg.get(
                                "spotcheck_max_minutes"))
                        proto.send_msg(self.request, res)
                elif mtype == "checkin_delete":
                    if role == "teacher":
                        res = svr.delete_checkins(msg.get("records") or [])
                        proto.send_msg(self.request, res)
                elif mtype == "project_delete":
                    if role == "teacher":
                        res = svr.delete_projects(msg.get("records") or [])
                        proto.send_msg(self.request, res)
                elif mtype == "leave_add":
                    if role == "teacher":
                        res = svr.add_leave(msg.get("student_id"),
                                            msg.get("date"),
                                            msg.get("reason", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "leave_review":
                    if role == "teacher":
                        res = svr.review_leave(msg.get("leave_id"),
                                               msg.get("status", ""))
                        proto.send_msg(self.request, res)
                elif mtype == "leave_delete":
                    if role == "teacher":
                        res = svr.delete_leave(msg.get("leave_id"))
                        proto.send_msg(self.request, res)
                elif mtype == "leave_request":
                    if role == "student":
                        res = svr.leave_request(student_id,
                                                msg.get("date"),
                                                msg.get("reason", ""))
                        proto.send_msg(self.request, res)
                else:
                    pass  # 忽略未知消息
        except (socket.timeout, ConnectionError, OSError):
            pass
        except Exception:
            pass
        finally:
            if role == "student":
                svr.student_logout(self)
            elif role == "teacher":
                svr.teacher_logout(self)


def main():
    svr = SigninServer()
    if not svr.start():
        print("服务器启动失败：所有候选端口均被占用")
        return
    print("科创生签到服务器已启动（端口 %d）：" % svr.port)
    for ip in proto.get_local_ips():
        print("  %s:%d" % (ip, svr.port))
    print("  127.0.0.1:%d (本机)" % svr.port)
    print("按 Ctrl+C 停止")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        svr.stop()
        print("已停止")


if __name__ == "__main__":
    main()
