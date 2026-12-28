# -*- coding: utf-8 -*-
"""科创生签到系统 - 学生端
功能：连接服务器、登录、签到/签退、上报科创项目、屏幕共享、心跳保活。
"""
import os
import re
import json
import time
import datetime
import socket
import threading
import queue
import tkinter as tk
from tkinter import ttk, messagebox

import config
import protocol as proto
import capture
import face_ui
import face_engine
import ui_theme
import uistate

# 学生端推送类消息：直接更新 UI，不进入响应队列
PUSH_TYPES = {"screen_start", "screen_stop", "screen_mode", "kicked",
              "checkin_event", "announce", "private_msg", "project_review",
              "project_deleted", "settings_update", "leave_result",
              "face_spotcheck", "face_spotcheck_cancel"}

CFG_FILE = os.path.join(config.DATA_DIR, "student_config.json")


def load_cfg():
    if os.path.exists(CFG_FILE):
        try:
            with open(CFG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_cfg(cfg):
    try:
        with open(CFG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class StudentApp:
    def __init__(self, root):
        self.root = root
        self.root.title("科创生签到系统 - 学生端 v%s" % config.APP_VERSION)
        _geom = str(uistate.get("student_geometry", "") or "")
        if re.match(r"^\d{3,4}x\d{3,4}$", _geom):
            self.root.geometry(_geom)
        else:
            self.root.geometry("800x730")
        # 统一放大全局字体与按钮（高分屏可读性）
        ui_theme.apply(self.root)

        self.sock = None
        self.student_id = None
        self.name = None
        self.logged_in = False
        self.screen_on = False
        self.screen_mode = "full"
        self.running = False
        self.resp_queue = queue.Queue()
        self.addr = config.DEFAULT_SERVER_ADDR
        self.port = config.SERVER_PORT
        self.reconnect_enabled = False
        self.settings = {"arrive_by": config.DEFAULT_ARRIVE_BY,
                         "leave_after": config.DEFAULT_LEAVE_AFTER}
        self.my_leaves = []
        self.has_face = False
        self._password = ""
        self._face_token = ""
        self.logout_requested = False   # 主动退出登录：关闭后回到统一登录窗口

        self.recv_thread = None
        self.heart_thread = None
        self.capture_thread = None
        self._spotcheck_id = None
        self._spotcheck_dialog = None

        cfg = load_cfg()
        self.last_addr = cfg.get("addr", config.DEFAULT_SERVER_ADDR)
        self.last_id = cfg.get("student_id", "")

        # 登录（学号/密码或刷脸）统一在登录窗口完成，此处只保存变量不再建旧登录页
        self.var_addr = tk.StringVar(value=self.last_addr)
        self.var_id = tk.StringVar(value=self.last_id)
        self.var_pwd = tk.StringVar()
        self._build_splash()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- UI 构建 ----------
    def _clear(self):
        for w in self.root.winfo_children():
            w.destroy()
        # 每次重建内容时放在独立容器里，播放一次滑入过渡
        self.page = tk.Frame(self.root, bg=ui_theme.BG)
        ui_theme.slide_in(self.page, offset=16)

    def _build_splash(self):
        """等待自动登录时的过渡界面（登录本身在统一登录窗口完成）"""
        self._clear()
        card_outer, card = ui_theme.card(self.page)
        card_outer.pack(padx=46, pady=46, fill="both", expand=True)
        card.configure(padx=26, pady=22)
        ttk.Label(card, text="科创生签到系统", style="Title.TLabel").pack(
            pady=(20, 6))
        self.lbl_splash = ttk.Label(card, text="正在登录，请稍候…",
                                    style="CardMuted.TLabel")
        self.lbl_splash.pack(pady=(0, 20))

    def _build_main(self):
        self._clear()
        top = ttk.Frame(self.page)
        top.pack(fill="x", padx=10, pady=8)
        self.lbl_welcome = ttk.Label(top, text="欢迎", font=("微软雅黑", 13, "bold"))
        self.lbl_welcome.pack(side="left")
        self.lbl_status = ttk.Label(top, text="● 在线", foreground="green")
        self.lbl_status.pack(side="left", padx=12)
        self.lbl_screen = ttk.Label(top, text="屏幕共享：未开启", foreground="gray")
        self.lbl_screen.pack(side="right")
        ttk.Button(top, text="修改密码", command=self.change_password_dialog
                   ).pack(side="right", padx=6)
        ttk.Button(top, text="退出登录", command=self.logout).pack(side="right", padx=6)

        # 签到区
        f1 = ttk.LabelFrame(self.page, text="签到")
        f1.pack(fill="x", padx=10, pady=6)
        self.lbl_day = ttk.Label(f1, text="", foreground="#d9534f",
                                 wraplength=720, justify="left")
        self.lbl_day.pack(anchor="w", padx=10, pady=(4, 0))
        row_btn = ttk.Frame(f1)
        row_btn.pack(fill="x")
        self.btn_checkin = ttk.Button(
            row_btn, text="签到（开始）", style="Success.TButton",
            command=lambda: self.do_checkin("in"))
        self.btn_checkin.pack(side="left", padx=6, pady=8)
        self.btn_checkout = ttk.Button(
            row_btn, text="签退（结束）", style="Warn.TButton",
            command=lambda: self.do_checkin("out"))
        self.btn_checkout.pack(side="left", padx=6, pady=8)
        self.btn_face_checkin = ttk.Button(
            row_btn, text="刷脸签到/签退", style="Accent.TButton",
            command=self.face_checkin)
        self.btn_face_checkin.pack(side="left", padx=6, pady=8)
        ttk.Button(row_btn, text="请假申请", command=self.leave_dialog
                   ).pack(side="left", padx=6, pady=8)
        self.btn_face_enroll = ttk.Button(row_btn, text="人脸录入",
                                          command=self.face_enroll)
        self.btn_face_enroll.pack(side="left", padx=6, pady=8)
        self.lbl_att = ttk.Label(f1, text="", foreground="#0a7")
        self.lbl_att.pack(anchor="e", padx=10, pady=(0, 6))
        self._update_att_label()
        self._update_face_button()

        # 今日记录
        f2 = ttk.LabelFrame(self.page, text="今日签到记录")
        f2.pack(fill="x", padx=10, pady=6)
        self.lst_records = tk.Listbox(f2, height=5)
        self.lst_records.pack(fill="x", padx=8, pady=6)

        # 项目上报
        f3 = ttk.LabelFrame(self.page, text="上报制作中的科创项目")
        f3.pack(fill="both", expand=True, padx=10, pady=6)
        row = ttk.Frame(f3)
        row.pack(fill="x", padx=8, pady=4)
        ttk.Label(row, text="项目名称：").pack(side="left")
        self.var_title = tk.StringVar()
        ttk.Entry(row, textvariable=self.var_title, width=30).pack(side="left", padx=4)
        ttk.Label(row, text="进度：").pack(side="left", padx=(12, 0))
        self.var_progress = tk.StringVar(value="进行中")
        ttk.Combobox(row, textvariable=self.var_progress, width=12,
                     values=["构思中", "进行中", "已完成", "遇到问题", "需帮助"]
                     ).pack(side="left", padx=4)
        ttk.Button(row, text="上报项目", command=self.report_project).pack(side="right")

        ttk.Label(f3, text="项目描述：").pack(anchor="w", padx=8)
        self.txt_desc = tk.Text(f3, height=4)
        self.txt_desc.pack(fill="x", padx=8)

        ttk.Label(f3, text="我的上报记录：").pack(anchor="w", padx=8, pady=(6, 0))
        self.lst_projects = tk.Listbox(f3, height=6)
        self.lst_projects.pack(fill="both", expand=True, padx=8, pady=6)

    def _today_day_type(self):
        """判断今天是否非上课日：返回 '' 或 '周末' / '节假日' / '法定节假日'"""
        return config.day_type(
            datetime.date.today(),
            self.settings.get("holidays") or [],
            self.settings.get("workdays") or [])

    def _update_att_label(self):
        try:
            day_type = self._today_day_type()
            if day_type:
                # 周末/节假日：当日不用考勤，禁用签到按钮
                self.lbl_att.config(
                    text="今日为%s（非上课日），无需考勤" % day_type,
                    foreground="#d9534f")
                try:
                    self.lbl_day.config(
                        text="今天为%s，无需签到/签退；如学校安排补课，"
                             "请老师在教师端「考勤设置」的调休上班日中"
                             "添加今天后再签到。" % day_type)
                except Exception:
                    pass
            else:
                text = "应到 %s · 离开 %s" % (
                    self.settings.get("arrive_by", ""),
                    self.settings.get("leave_after", ""))
                today = time.strftime("%Y-%m-%d")
                if any(lv.get("date") == today and lv.get("status") == "已批准"
                       for lv in self.my_leaves):
                    text += "（今日已请假）"
                self.lbl_att.config(text=text, foreground="#0a7")
                try:
                    self.lbl_day.config(text="")
                except Exception:
                    pass
            state = "disabled" if day_type else "normal"
            for name in ("btn_checkin", "btn_checkout", "btn_face_checkin"):
                btn = getattr(self, name, None)
                if btn is not None:
                    btn.config(state=state)
        except Exception:
            pass

    def leave_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("请假申请")
        win.geometry("400x300")
        ttk.Label(win, text="请假日期（YYYY-MM-DD）：").pack(anchor="w", padx=16, pady=(16, 2))
        var_date = tk.StringVar(value=time.strftime("%Y-%m-%d"))
        ttk.Entry(win, textvariable=var_date, width=16).pack(anchor="w", padx=16)
        ttk.Label(win, text="请假原因：").pack(anchor="w", padx=16, pady=(10, 2))
        txt = tk.Text(win, height=5)
        txt.pack(fill="x", padx=16)

        def submit():
            if not self.sock or not self.logged_in:
                messagebox.showwarning("提示", "当前未连接服务器", parent=win)
                return
            date = var_date.get().strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                messagebox.showwarning("提示", "日期格式应为 YYYY-MM-DD", parent=win)
                return
            res = self._request({"type": "leave_request", "date": date,
                                 "reason": txt.get("1.0", "end").strip()})
            if res and res.get("ok"):
                win.destroy()
                messagebox.showinfo("已提交", res.get("msg", "请假申请已提交"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "提交失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=16, pady=10)
        ttk.Button(bar, text="提交申请", command=submit).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    # ---------- 连接/登录 ----------
    def _connect(self, addr, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(8)
        s.connect((addr, port))
        s.settimeout(None)
        return s

    def _fill_projects(self, projects):
        self.lst_projects.delete(0, "end")
        for p in projects:
            line = "[%s] %s（%s）" % (p.get("time", ""), p.get("title", ""),
                                     p.get("progress", ""))
            if p.get("review"):
                line += "  教师点评：%s【%s】" % (p.get("review"),
                                            p.get("status", ""))
            self.lst_projects.insert("end", line)

    @staticmethod
    def parse_addr(text):
        """支持 'IP' 或 'IP:端口'，返回 (host, port)"""
        text = (text or "").strip()
        if ":" in text:
            host, port = text.rsplit(":", 1)
            try:
                return host.strip(), int(port)
            except ValueError:
                return text, config.SERVER_PORT
        return text, config.SERVER_PORT

    def do_login(self, sid=None, password=None, face_token=None):
        addr_text = self.var_addr.get().strip()
        sid = (sid if sid is not None else self.var_id.get()).strip()
        if password is None:
            password = self.var_pwd.get()
        if not addr_text:
            messagebox.showwarning("提示", "请填写服务器地址")
            self._back_to_login()
            return
        if not sid:
            messagebox.showwarning("提示", "请填写学号，或使用「刷脸登录」")
            self._back_to_login()
            return
        if not face_token and not password.strip():
            messagebox.showwarning("提示", "请填写密码，或使用「刷脸登录」")
            self._back_to_login()
            return
        addr, port = self.parse_addr(addr_text)
        try:
            self.sock = self._connect(addr, port)
        except Exception as e:
            messagebox.showerror("连接失败", "无法连接服务器 %s:%d\n%s" %
                                 (addr, port, e))
            self._back_to_login()
            return
        # 先启动接收线程，登录响应走响应队列（避免与推送乱序/抢读）
        self.running = True
        self._drain_queue()
        self.recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
        self.recv_thread.start()
        res = self._request({"type": "student_login",
                             "student_id": sid, "password": password,
                             "face_token": face_token})
        if not res or not res.get("ok"):
            self.running = False
            self._safe_close()
            messagebox.showerror("登录失败",
                                 res.get("msg", "未知错误") if res else "无响应")
            self._back_to_login()
            return
        self.student_id = sid
        self.name = res.get("name", sid)
        self._password = password if not face_token else ""
        self._face_token = face_token or ""
        self.addr = addr
        self.port = port
        self.logged_in = True
        self.reconnect_enabled = True
        self.settings = res.get("settings", self.settings)
        self.my_leaves = res.get("my_leaves", [])
        self.has_face = res.get("has_face", False)
        save_cfg({"addr": addr_text, "student_id": sid})
        name = self.name

        self._build_main()
        self.lbl_welcome.config(text="欢迎  %s（学号 %s）" % (name, sid))
        for r in res.get("today_records", []):
            self.lst_records.insert("end", "[%s] %s%s%s" %
                                    (r["time"], "签到" if r["type"] == "in" else "签退",
                                     "（迟到）" if r.get("late") else "",
                                     "（早退）" if r.get("early") else ""))
        self._fill_projects(res.get("my_projects", []))

        self.heart_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heart_thread.start()
        # 离线期间老师发来的留言：上线后按顺序弹出
        pending = res.get("pending_messages") or []
        if pending:
            self.root.after(300, lambda ms=pending: self._show_pending_messages(ms))

    def _show_pending_messages(self, msgs):
        """依次弹窗显示离线留言（老师不在线时发送的消息）"""
        msgs = list(msgs or [])
        if not msgs:
            return
        m = msgs[0]
        messagebox.showinfo(
            "教师消息（离线留言）",
            "%s\n\n—— %s  %s" % (m.get("text", ""),
                                m.get("from", "教师"),
                                m.get("time", "")),
            parent=self.root)
        if len(msgs) > 1:
            self.root.after(80, lambda: self._show_pending_messages(msgs[1:]))

    # ---------- 网络线程 ----------
    def _drain_queue(self):
        try:
            while True:
                self.resp_queue.get_nowait()
        except queue.Empty:
            pass

    def _request(self, msg, timeout=10):
        self._drain_queue()
        try:
            proto.send_msg(self.sock, msg)
        except Exception as e:
            messagebox.showerror("发送失败", str(e))
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.running:
                return None
            try:
                return self.resp_queue.get_nowait()
            except queue.Empty:
                self.root.update()
                time.sleep(0.05)
        return None

    def _recv_loop(self):
        while self.running:
            try:
                msg = proto.recv_msg(self.sock)
            except Exception:
                break
            if msg is None:
                break
            try:
                if msg.get("type") in PUSH_TYPES:
                    self.root.after(0, self._handle_msg, msg)
                else:
                    self.resp_queue.put(msg)
            except Exception:
                break  # 窗口已销毁
        try:
            self.root.after(0, self._on_connection_lost)
        except Exception:
            pass

    def _heartbeat_loop(self):
        while self.running:
            try:
                proto.send_msg(self.sock, {"type": "heartbeat"})
            except Exception:
                break
            time.sleep(config.HEARTBEAT_INTERVAL)

    def _capture_loop(self):
        # 屏幕墙用缩略图流（低分辨率/低帧率），单独放大用高清流
        params = {
            "full": (config.SCREEN_MAX_WIDTH, config.SCREEN_JPEG_QUALITY,
                     config.SCREEN_INTERVAL),
            "thumb": (config.SCREEN_THUMB_WIDTH, config.SCREEN_THUMB_QUALITY,
                      config.SCREEN_THUMB_INTERVAL),
        }
        while self.running and self.screen_on:
            width, quality, interval = params.get(
                self.screen_mode, params["full"])
            try:
                frame = capture.grab_screen_base64(width, quality)
                proto.send_msg(self.sock, {"type": "screen_frame", "frame": frame})
            except Exception:
                break
            time.sleep(interval)
        self.root.after(0, self._reset_screen_label)

    def _reset_screen_label(self):
        try:
            self.lbl_screen.config(text="屏幕共享：未开启", foreground="gray")
        except Exception:
            pass

    # ---------- 消息处理 ----------
    def _handle_msg(self, msg):
        mtype = msg.get("type")
        if mtype == "screen_start":
            self.screen_mode = msg.get("mode", "full")
            if not self.screen_on:
                self.screen_on = True
                self.lbl_screen.config(text="屏幕共享：进行中（教师正在查看）",
                                       foreground="red")
                self.capture_thread = threading.Thread(
                    target=self._capture_loop, daemon=True)
                self.capture_thread.start()
        elif mtype == "screen_mode":
            self.screen_mode = msg.get("mode", "full")
        elif mtype == "screen_stop":
            self.screen_on = False
        elif mtype == "kicked":
            # 被教师断开（或同账号在其他处登录）：提示后直接关闭学生端窗口，
            # 不再显示多余的登录界面
            self.reconnect_enabled = False
            self.running = False
            self.screen_on = False
            self.logged_in = False
            self._safe_close()
            messagebox.showinfo(
                "连接已断开",
                msg.get("msg") or "您已被教师断开连接，程序将退出",
                parent=self.root)
            try:
                self.root.destroy()
            except Exception:
                pass
        elif mtype == "face_spotcheck":
            self._start_face_spotcheck(msg)
        elif mtype == "face_spotcheck_cancel":
            self._cancel_face_spotcheck(msg)
        elif mtype == "checkin_event":
            rec = msg.get("record", {})
            if rec.get("student_id") == self.student_id:
                self.lst_records.insert("end", "[%s] %s%s%s" %
                                        (rec["time"],
                                         "签到" if rec["type"] == "in" else "签退",
                                         "（迟到）" if rec.get("late") else "",
                                         "（早退）" if rec.get("early") else ""))
                self.lst_records.see("end")
        elif mtype == "settings_update":
            self.settings["arrive_by"] = msg.get("arrive_by", "")
            self.settings["leave_after"] = msg.get("leave_after", "")
            if msg.get("holidays") is not None:
                self.settings["holidays"] = msg.get("holidays") or []
            if msg.get("workdays") is not None:
                self.settings["workdays"] = msg.get("workdays") or []
            self._update_att_label()
        elif mtype == "leave_result":
            lv = msg.get("leave", {})
            self.my_leaves = [x for x in self.my_leaves
                              if x.get("id") != lv.get("id")] + [lv]
            self._update_att_label()
            messagebox.showinfo(
                "请假通知",
                "请假日期：%s\n审批结果：%s" % (lv.get("date", ""),
                                           lv.get("status", "")))
        elif mtype == "announce":
            messagebox.showinfo("教师公告",
                                "%s\n\n（%s）" % (msg.get("text", ""),
                                               msg.get("time", "")))
        elif mtype == "private_msg":
            messagebox.showinfo(
                "教师消息",
                "%s\n\n—— %s  %s" % (msg.get("text", ""),
                                    msg.get("from", "教师"),
                                    msg.get("time", "")))
        elif mtype == "project_review":
            p = msg.get("project", {})
            self.lst_projects.insert(
                "end", "[点评] %s — %s【%s】" % (
                    p.get("title", ""), p.get("review", ""), p.get("status", "")))
            self.lst_projects.see("end")
            messagebox.showinfo(
                "收到教师点评",
                "项目：%s\n状态：%s\n点评：%s" % (
                    p.get("title", ""), p.get("status", ""), p.get("review", "")))
        elif mtype == "project_deleted":
            # 教师删除了项目上报记录，同步从「我的上报记录」中移除
            for it in msg.get("items") or []:
                prefix = "[%s] %s（" % (it.get("time", ""), it.get("title", ""))
                for idx in range(self.lst_projects.size() - 1, -1, -1):
                    if str(self.lst_projects.get(idx)).startswith(prefix):
                        self.lst_projects.delete(idx)

    def _on_connection_lost(self):
        if not self.logged_in:
            return
        self.logged_in = False
        self.running = False
        self.screen_on = False
        self._safe_close()
        if not self.reconnect_enabled:
            self._back_to_login()
            return
        self._set_status("● 重连中…", "orange")
        threading.Thread(target=self._reconnect_loop, daemon=True).start()

    def _set_status(self, text, color="green"):
        try:
            self.lbl_status.config(text=text, foreground=color)
        except Exception:
            pass

    def _reconnect_loop(self):
        """断线后自动重连，最多尝试约 60 秒"""
        for attempt in range(20):
            if not self.reconnect_enabled:
                return
            time.sleep(2)
            if not self.reconnect_enabled:
                return
            # 注意：这里在后台线程中直接收发登录消息（不经过 Tk 的 update）
            sock = None
            try:
                sock = self._connect(self.addr, self.port)
                proto.send_msg(sock, {"type": "student_login",
                                      "student_id": self.student_id,
                                      "password": self._password,
                                      "face_token": self._face_token})
                res = proto.recv_msg(sock)
            except Exception:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                continue
            if res and res.get("ok"):
                self.sock = sock
                self.running = True
                self.recv_thread = threading.Thread(target=self._recv_loop,
                                                    daemon=True)
                self.recv_thread.start()
                self.root.after(0, self._on_reconnected, res)
                return
            try:
                sock.close()
            except Exception:
                pass
            # 登录被拒（如被教师删除），不再重试
            self.reconnect_enabled = False
            self.root.after(0, self._on_reconnect_failed,
                            (res or {}).get("msg", "登录被拒绝"))
            return
        self.root.after(0, self._on_reconnect_failed,
                        "多次重连失败，请检查网络或服务器是否开启")

    def _on_reconnected(self, res):
        if not self.reconnect_enabled:
            return
        self.logged_in = True
        self._set_status("● 在线", "green")
        self.lbl_screen.config(text="屏幕共享：未开启", foreground="gray")
        self.lst_records.delete(0, "end")
        self.settings = res.get("settings", self.settings)
        self.my_leaves = res.get("my_leaves", [])
        self._update_att_label()
        for r in res.get("today_records", []):
            self.lst_records.insert("end", "[%s] %s%s%s" %
                                    (r["time"], "签到" if r["type"] == "in" else "签退",
                                     "（迟到）" if r.get("late") else "",
                                     "（早退）" if r.get("early") else ""))
        self._fill_projects(res.get("my_projects", []))
        pending = res.get("pending_messages") or []
        if pending:
            self.root.after(300, lambda ms=pending: self._show_pending_messages(ms))
        if not (self.heart_thread and self.heart_thread.is_alive()):
            self.heart_thread = threading.Thread(target=self._heartbeat_loop,
                                                 daemon=True)
            self.heart_thread.start()
        messagebox.showinfo("已重新连接", "已恢复与服务器的连接")

    def _on_reconnect_failed(self, msg):
        self.reconnect_enabled = False
        messagebox.showerror("连接断开", msg)
        self._back_to_login()

    # ---------- 业务 ----------
    # ---------- 人脸 ----------
    def _update_face_button(self):
        try:
            self.btn_face_enroll.config(
                text="人脸录入（已录入）" if self.has_face else "人脸录入（未录入）")
        except Exception:
            pass

    def _sync_request(self, msg, timeout=10.0):
        """未登录（刷脸登录）时使用临时连接收发一次消息"""
        addr, port = self.parse_addr(self.var_addr.get())
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect((addr, port))
            proto.send_msg(s, msg)
            return proto.recv_msg(s)
        except Exception as e:
            messagebox.showerror("连接失败", "无法连接服务器 %s:%d\n%s"
                                 % (addr, port, e))
            return None
        finally:
            try:
                if s:
                    s.close()
            except Exception:
                pass

    def _ensure_addr(self):
        """刷脸登录前确保有服务器地址：为空时自动搜索局域网"""
        text = self.var_addr.get().strip()
        if text:
            return text
        found = proto.discover_servers(config.DISCOVERY_MAGIC,
                                       config.DISCOVERY_PORTS, timeout=2.0)
        if not found:
            return ""
        ip, port = found[0]
        text = ip if port == config.SERVER_PORT else "%s:%d" % (ip, port)
        self.var_addr.set(text)
        return text

    def face_login(self):
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            self._back_to_login()
            return
        if not self._ensure_addr():
            messagebox.showwarning("提示",
                                   "未找到服务器，请先填写教师端显示的地址")
            self._back_to_login()
            return

        def done(frames):
            if not frames:
                # 取消刷脸：回到统一登录窗口
                self._back_to_login()
                return
            res = self._sync_request({"type": "face_identify",
                                      "frames": frames})
            if not res or not res.get("ok"):
                messagebox.showwarning("识别失败",
                                       res.get("msg", "未识别到已录入的学生")
                                       if res else "无响应")
                self._back_to_login()
                return
            if res.get("role") == "teacher":
                messagebox.showinfo("提示", "识别到教师人脸（%s），请在登录窗口选择「教师」身份刷脸登录"
                                    % res.get("name", ""))
                self._back_to_login()
                return
            sid = res.get("student_id", "")
            token = res.get("face_token", "")
            # 识别成功后直接登录，无需再输入学号/密码
            self.var_id.set(sid)
            self.do_login(sid, face_token=token)

        face_ui.show_capture(
            self.root, "刷脸登录", "identify", done,
            hint="请正对摄像头，点「确认」后自动采集 3 帧并直接登录")

    def face_enroll(self):
        if not self.logged_in:
            messagebox.showwarning("提示", "请先登录")
            return
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            return

        def done(frames):
            if not frames:
                return
            res = self._request({"type": "face_enroll",
                                 "student_id": self.student_id,
                                 "frames": frames})
            if res and res.get("ok"):
                self.has_face = True
                self._update_face_button()
                messagebox.showinfo("完成", res.get("msg", "人脸录入成功"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "录入失败") if res else "无响应")

        face_ui.show_capture(
            self.root, "人脸录入", "enroll", done,
            hint="请正对摄像头，按提示采集 %d 张；略微转动头部可提高识别率"
                 % config.FACE_SAMPLES)

    # ---------- 不定时人脸抽查 ----------
    def _start_face_spotcheck(self, msg):
        check_id = msg.get("check_id")
        timeout = int(msg.get("timeout", config.SPOTCHECK_TIMEOUT_SECONDS))
        if self._spotcheck_id is not None:
            self._request({"type": "face_spotcheck_response",
                           "check_id": check_id, "frames": [],
                           "error": "学生端正处理上一次抽查"})
            return
        self._spotcheck_id = check_id

        def submit(frames=None, error=""):
            if self._spotcheck_id != check_id:
                return
            self._spotcheck_id = None
            self._spotcheck_dialog = None
            res = self._request({"type": "face_spotcheck_response",
                                 "check_id": check_id,
                                 "frames": frames or [], "error": error},
                                timeout=25)
            if res and res.get("ok"):
                if res.get("passed"):
                    messagebox.showinfo("人脸抽查", res.get("msg", "核验通过"),
                                        parent=self.root)
                else:
                    messagebox.showwarning("人脸抽查", res.get("msg", "核验未通过"),
                                           parent=self.root)
            elif res:
                messagebox.showinfo("人脸抽查", res.get("msg", "本次抽查已结束"),
                                    parent=self.root)

        def cancelled():
            submit([], "学生取消了人脸核验")

        self._spotcheck_dialog = face_ui.show_capture(
            self.root, "随机人脸核验", "verify",
            lambda frames: submit(frames, "" if frames else "未检测到人脸"),
            hint="为防止签到后中途离开，请正对摄像头；就绪后自动采集 3 帧，"
                 "请在 %d 秒内完成" % timeout,
            auto=True, on_cancel=cancelled)
        if self._spotcheck_dialog is None:
            submit([], "人脸组件不可用，无法打开核验窗口")

    def _cancel_face_spotcheck(self, msg):
        if self._spotcheck_id != msg.get("check_id"):
            return
        self._spotcheck_id = None
        dialog = self._spotcheck_dialog
        self._spotcheck_dialog = None
        if dialog is not None:
            try:
                dialog.close()
            except Exception:
                pass
        if msg.get("status") == "超时":
            messagebox.showwarning("人脸抽查", "本次人脸核验已超时，结果已通知教师",
                                   parent=self.root)

    def face_checkin(self):
        if not self.logged_in:
            messagebox.showwarning("提示", "请先登录")
            return
        if not self.has_face:
            messagebox.showinfo("提示", "尚未录入人脸，请先点「人脸录入」")
            return
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            return
        win = tk.Toplevel(self.root)
        win.title("刷脸签到/签退")
        win.geometry("320x180")
        ttk.Label(win, text="请选择要进行的操作",
                  font=("微软雅黑", 11)).pack(pady=14)

        def choose(ctype):
            win.destroy()
            self._capture_and_checkin(ctype)

        bar = ttk.Frame(win)
        bar.pack(pady=8)
        ttk.Button(bar, text="刷脸签到",
                   command=lambda: choose("in")).pack(side="left", padx=10)
        ttk.Button(bar, text="刷脸签退",
                   command=lambda: choose("out")).pack(side="left", padx=10)
        ttk.Button(win, text="取消", command=win.destroy).pack(pady=6)

    def _capture_and_checkin(self, ctype):
        def done(frames):
            if not frames:
                return
            res = self._request({"type": "checkin", "ctype": ctype,
                                 "faces": frames}, timeout=25)
            if res and res.get("ok"):
                messagebox.showinfo("成功", res.get("msg", "操作成功"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "操作失败") if res else "无响应")

        face_ui.show_capture(self.root, "刷脸%s" % ("签到" if ctype == "in" else "签退"),
                             "verify", done,
                             hint="请正对摄像头，点「确认」后自动采集 3 帧完成本人核验")

    def do_checkin(self, ctype):
        res = self._request({"type": "checkin", "ctype": ctype})
        if res and res.get("ok"):
            messagebox.showinfo("成功", res.get("msg", "操作成功"))
        else:
            messagebox.showerror("失败", res.get("msg", "操作失败") if res else "无响应")

    def report_project(self):
        title = self.var_title.get().strip()
        desc = self.txt_desc.get("1.0", "end").strip()
        progress = self.var_progress.get().strip()
        if not title:
            messagebox.showwarning("提示", "请填写项目名称")
            return
        res = self._request({"type": "project_report",
                             "title": title, "desc": desc,
                             "progress": progress})
        if res and res.get("ok"):
            self.lst_projects.insert("end", "[%s] %s（%s）" %
                                     (time.strftime("%H:%M:%S"), title, progress))
            self.var_title.set("")
            self.txt_desc.delete("1.0", "end")
            messagebox.showinfo("成功", "项目已上报")
        else:
            messagebox.showerror("失败", res.get("msg", "上报失败") if res else "无响应")

    # ---------- 修改密码 ----------
    def change_password_dialog(self):
        if not self.logged_in:
            messagebox.showwarning("提示", "请先登录")
            return
        win = tk.Toplevel(self.root)
        win.title("修改登录密码")
        win.geometry("440x320")
        win.transient(self.root)

        frm = ttk.Frame(win)
        frm.pack(fill="x", padx=20, pady=14)
        ttk.Label(frm, text="原密码：").grid(row=0, column=0, sticky="e", pady=6)
        var_old = tk.StringVar()
        ttk.Entry(frm, textvariable=var_old, show="*", width=22).grid(
            row=0, column=1, pady=6)
        ttk.Label(frm, text="新密码：").grid(row=1, column=0, sticky="e", pady=6)
        var_new = tk.StringVar()
        ttk.Entry(frm, textvariable=var_new, show="*", width=22).grid(
            row=1, column=1, pady=6)
        ttk.Label(frm, text="确认新密码：").grid(row=2, column=0, sticky="e", pady=6)
        var_new2 = tk.StringVar()
        ttk.Entry(frm, textvariable=var_new2, show="*", width=22).grid(
            row=2, column=1, pady=6)
        ttk.Label(win, text="新密码至少 4 位；修改后下次登录请使用新密码",
                  foreground="gray").pack()

        def submit():
            new = var_new.get().strip()
            if len(new) < 4:
                messagebox.showwarning("提示", "新密码至少 4 位", parent=win)
                return
            if new != var_new2.get().strip():
                messagebox.showwarning("提示", "两次输入的新密码不一致",
                                       parent=win)
                return
            res = self._request({"type": "change_password",
                                 "old_password": var_old.get(),
                                 "new_password": new})
            if res and res.get("ok"):
                self._password = new
                win.destroy()
                messagebox.showinfo("成功", res.get("msg", "密码已修改"))
            else:
                messagebox.showerror(
                    "失败", res.get("msg", "修改失败") if res else "无响应",
                    parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=20, pady=12)
        ttk.Button(bar, text="确认修改", command=submit).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    # ---------- 退出 ----------
    def _back_to_login(self):
        """关闭学生端并回到统一登录窗口"""
        self.reconnect_enabled = False
        self.running = False
        self.screen_on = False
        self.logged_in = False
        self._password = ""
        self._face_token = ""
        self._safe_close()
        self.logout_requested = True
        try:
            self.root.destroy()
        except Exception:
            pass

    def logout(self):
        """学生主动点击「退出登录」：关闭学生端并重新打开统一登录窗口"""
        self._back_to_login()

    def _safe_close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def on_close(self):
        self.reconnect_enabled = False
        self.running = False
        self.screen_on = False
        self._safe_close()
        try:
            uistate.set_value("student_geometry", "%dx%d" % (
                self.root.winfo_width(), self.root.winfo_height()))
        except Exception:
            pass
        self.root.destroy()


def run(addr=None, sid=None, password=None, auto_face=False):
    if not (sid and password) and not auto_face:
        # 不再提供旧版学生端独立登录页，直接打开统一登录窗口
        try:
            import main
            main.LoginWindow()
        except Exception:
            pass
        return
    root = tk.Tk()
    try:
        root.iconbitmap(config.resource_path("app.ico"))
    except Exception:
        pass
    app = StudentApp(root)
    if addr:
        app.var_addr.set(addr)
    if sid:
        app.var_id.set(sid)
    if password:
        app.var_pwd.set(password)
    if sid and password:
        # 由统一入口带入学号+密码时，自动登录
        root.after(150, app.do_login)
    elif auto_face:
        root.after(150, app.face_login)
    root.mainloop()
    if app.logout_requested:
        # 主动退出登录后重新显示统一登录窗口（与学生端登录入口一致）
        try:
            import main
            main.LoginWindow()
        except Exception:
            pass


if __name__ == "__main__":
    run()
